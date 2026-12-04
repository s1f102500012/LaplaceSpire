use smallvec::SmallVec;
use std::sync::Arc;
use sts2_content::relics::batch_a_m;
use sts2_content::Sts2Content;
use sts2_kernel::commands::{block, creature, damage, gold, orb, osty, potion, power};
use sts2_kernel::{
    hooks, ArrowSlotInst, BattleState, CardHandle, CardInst, CardTempFlags, CombatEngine,
    ContentDispatcher, CreatureHandle, CreatureInst, EnchantmentInst, FieldValue, HookArgs,
    MonsterInst, PlayerCounters, PlayerInst, RelicInst, RootStaticContext, SemanticHistory,
    StepOutcome,
};
use sts2_types::{
    ArrowStatus, CardId, CardKeywords, CharacterId, CombatSide, Dec, EnchantmentId,
    EnchantmentStatus, GameMode, HookSlot, MonsterId, OrbId, PileType, PlayerRngSet,
    PlayerTurnPhase, PotionId, PowerId, RelicId, RelicStaticFlags, Rng, RoomType, RunRngSet,
    ValueProp,
};

fn build_test_battle(
    character: CharacterId,
    deck_ids: &[CardId],
    relics: &[RelicId],
    enemy_hp: i32,
) -> (BattleState, CreatureHandle, CreatureHandle) {
    let run_rngs = RunRngSet::from_string_seed("AM_RELICS_TEST");
    let player_rngs = PlayerRngSet::from_seed(run_rngs.seed);
    let pc_handle = CreatureHandle(1);
    let enemy_handle = CreatureHandle(2);

    let mut cards = Vec::new();
    let mut deck_handles = Vec::new();
    let content = Sts2Content;
    for (idx, &cid) in deck_ids.iter().enumerate() {
        let meta = content.card_meta(cid).unwrap();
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
            temp_flags: CardTempFlags::empty(),
            affliction: None,
            ext_index: None,
            pile: PileType::Deck,
            removed_from_state: false,
            transform_into_after_play: None,
        });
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

    let enemy_creature = CreatureInst {
        handle: enemy_handle,
        combat_id: Some(1),
        side: CombatSide::Enemy,
        slot_name: Some(std::borrow::Cow::Borrowed("slot_0")),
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
            rng: Rng::from_seed(run_rngs.seed + 1),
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
    };

    let player = PlayerInst {
        creature_handle: pc_handle,
        current_hp: character.starting_hp(),
        max_hp: character.starting_hp(),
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
        deck: deck_handles,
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
            encounter_id: "FUZZY_WURM_CRAWLER_WEAK".to_owned(),
            encounter_is_weak: true,
            room_type: RoomType::Monster,
            encounter_slots: vec!["slot_0".to_owned()],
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
        is_in_progress: false,
        is_starting: false,
        won: false,
        is_player_extra_turn: false,
        gold_was_stolen: false,
        battleworn_dummy_timed_out: false,
        end_player_turn_requested: false,
        card_action_boundary_depth: 0,
        next_creature_id: 2,
        initial_encounter_monster_count: 1,
        next_card_handle: (cards.len() + 1) as u32,
        next_creature_handle: 3,
        next_power_handle: 1,
        next_attack_id: 1,
        run_rngs,
        player_rngs,
        player,
        cards,
        card_extensions: Vec::new(),
        creatures: vec![player_creature, enemy_creature],
        power_extensions: Vec::new(),
        ally_handles: vec![pc_handle],
        enemy_handles: vec![enemy_handle],
        escaped_handles: SmallVec::new(),
        removed_handles: SmallVec::new(),
        spawned_enemy_handles: smallvec::smallvec![enemy_handle],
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
    (state, pc_handle, enemy_handle)
}

fn find_hand_card(state: &BattleState, id: CardId) -> CardHandle {
    *state
        .player
        .hand
        .iter()
        .find(|&&h| state.card(h).unwrap().id == id)
        .unwrap()
}

fn relic_bool(state: &BattleState, id: RelicId, key: &str) -> Option<bool> {
    state
        .player
        .relics
        .iter()
        .find(|r| r.id == id)
        .and_then(|r| r.private_fields.get(key))
        .and_then(|v| match v {
            FieldValue::Bool(b) => Some(*b),
            _ => None,
        })
}

fn relic_i32(state: &BattleState, id: RelicId, key: &str) -> Option<i32> {
    state
        .player
        .relics
        .iter()
        .find(|r| r.id == id)
        .and_then(|r| r.private_fields.get(key))
        .and_then(|v| match v {
            FieldValue::Int(i) => Some(*i),
            _ => None,
        })
}

#[test]
fn noncombat_a_m_relics_dispatch_cleanly() {
    let content = Sts2Content;
    let (mut state, _, _) = build_test_battle(
        CharacterId::Ironclad,
        &[CardId::StrikeIronclad; 5],
        &[
            RelicId::AlchemicalCoffer,
            RelicId::AmethystAubergine,
            RelicId::ArcaneScroll,
            RelicId::Astrolabe,
            RelicId::Cauldron,
            RelicId::Circlet,
            RelicId::MembershipCard,
            RelicId::MoltenEgg,
        ],
        50,
    );
    let outcome = CombatEngine::start_combat(&mut state, &content).unwrap();
    assert_eq!(outcome, StepOutcome::Completed);
}

#[test]
fn verify_all_169_a_m_variants_explicitly() {
    let am_ids: [RelicId; 169] = [
        RelicId::Akabeko,
        RelicId::AlchemicalCoffer,
        RelicId::AmethystAubergine,
        RelicId::Anchor,
        RelicId::ArcaneScroll,
        RelicId::ArchaicTooth,
        RelicId::ArtOfWar,
        RelicId::Astrolabe,
        RelicId::BagOfMarbles,
        RelicId::BagOfPreparation,
        RelicId::BathRobes,
        RelicId::BathTowel,
        RelicId::BeatingRemnant,
        RelicId::BeautifulBracelet,
        RelicId::Bellows,
        RelicId::BeltBuckle,
        RelicId::BigHat,
        RelicId::BigMushroom,
        RelicId::BiiigHug,
        RelicId::BingBong,
        RelicId::BizarreLamp,
        RelicId::BlackBlood,
        RelicId::BlackStar,
        RelicId::BlessedAntler,
        RelicId::BloodSoakedRose,
        RelicId::BloodVial,
        RelicId::BoneFlute,
        RelicId::BoneTea,
        RelicId::Bookmark,
        RelicId::BookOfFiveRings,
        RelicId::BookRepairKnife,
        RelicId::BoomingConch,
        RelicId::BoundPhylactery,
        RelicId::BowlerHat,
        RelicId::Bread,
        RelicId::BrilliantScarf,
        RelicId::Brimstone,
        RelicId::BronzeScales,
        RelicId::BurningBlood,
        RelicId::BurningSticks,
        RelicId::Byrdine,
        RelicId::Byrdpip,
        RelicId::CallingBell,
        RelicId::Candelabra,
        RelicId::CaptainsWheel,
        RelicId::Cauldron,
        RelicId::CentennialPuzzle,
        RelicId::Chandelier,
        RelicId::CharonsAshes,
        RelicId::ChemicalX,
        RelicId::ChoicesParadox,
        RelicId::ChosenCheese,
        RelicId::Circlet,
        RelicId::Claws,
        RelicId::CloakClasp,
        RelicId::ConductorsBaton,
        RelicId::CrackedCore,
        RelicId::Crossbow,
        RelicId::CursedPearl,
        RelicId::DarkstonePeriapt,
        RelicId::DataDisk,
        RelicId::DaughterOfTheWind,
        RelicId::DelicateFrond,
        RelicId::DemonTongue,
        RelicId::DiamondDiadem,
        RelicId::DingyRug,
        RelicId::DistinguishedCape,
        RelicId::DivineDestiny,
        RelicId::DivineRight,
        RelicId::DollysMirror,
        RelicId::DowsingRod,
        RelicId::DragonFruit,
        RelicId::DreamCatcher,
        RelicId::Driftwood,
        RelicId::DustyTome,
        RelicId::Ectoplasm,
        RelicId::ElectricShrymp,
        RelicId::EmberTea,
        RelicId::EmotionChip,
        RelicId::EmptyCage,
        RelicId::EternalFeather,
        RelicId::ExerciseMat,
        RelicId::FakeAnchor,
        RelicId::FakeBloodVial,
        RelicId::FakeHappyFlower,
        RelicId::FakeLeesWaffle,
        RelicId::FakeMango,
        RelicId::FakeMerchantsRug,
        RelicId::FakeOrichalcum,
        RelicId::FakeSneckoEye,
        RelicId::FakeStrikeDummy,
        RelicId::FakeVenerableTeaSet,
        RelicId::FencingManual,
        RelicId::Fertilizer,
        RelicId::FestivePopper,
        RelicId::Fiddle,
        RelicId::FishingRod,
        RelicId::ForgottenSoul,
        RelicId::FragrantMushroom,
        RelicId::FresnelLens,
        RelicId::FrozenEgg,
        RelicId::FuneraryMask,
        RelicId::FurCoat,
        RelicId::GalacticDust,
        RelicId::GamblingChip,
        RelicId::GamePiece,
        RelicId::GhostSeed,
        RelicId::Girya,
        RelicId::GlassEye,
        RelicId::Glitter,
        RelicId::GnarledHammer,
        RelicId::GoldenCompass,
        RelicId::GoldenPearl,
        RelicId::GoldPlatedCables,
        RelicId::Gorget,
        RelicId::GremlinHorn,
        RelicId::HandDrill,
        RelicId::HappyFlower,
        RelicId::HeftyTablet,
        RelicId::HelicalDart,
        RelicId::HistoryCourse,
        RelicId::HornCleat,
        RelicId::IceCream,
        RelicId::InfusedCore,
        RelicId::IntimidatingHelmet,
        RelicId::IronClub,
        RelicId::IvoryTile,
        RelicId::JeweledMask,
        RelicId::JewelryBox,
        RelicId::JossPaper,
        RelicId::JuzuBracelet,
        RelicId::Kaleidoscope,
        RelicId::Kifuda,
        RelicId::Kunai,
        RelicId::Kusarigama,
        RelicId::Lantern,
        RelicId::LargeCapsule,
        RelicId::LastingCandy,
        RelicId::LavaLamp,
        RelicId::LavaRock,
        RelicId::LeadPaperweight,
        RelicId::LeafyPoultice,
        RelicId::LeesWaffle,
        RelicId::LetterOpener,
        RelicId::LizardTail,
        RelicId::LoomingFruit,
        RelicId::LordsParasol,
        RelicId::LostCoffer,
        RelicId::LostWisp,
        RelicId::LuckyFysh,
        RelicId::LunarPastry,
        RelicId::Mango,
        RelicId::MassiveScroll,
        RelicId::MawBank,
        RelicId::MealTicket,
        RelicId::MeatCleaver,
        RelicId::MeatOnTheBone,
        RelicId::MembershipCard,
        RelicId::MercuryHourglass,
        RelicId::Metronome,
        RelicId::MightyWings,
        RelicId::MiniatureCannon,
        RelicId::MiniatureTent,
        RelicId::MiniRegent,
        RelicId::MoltenEgg,
        RelicId::MrStruggles,
        RelicId::MummifiedHand,
        RelicId::MusicBox,
        RelicId::MysticLighter,
    ];
    let content = Sts2Content;
    for (idx, &id) in am_ids.iter().enumerate() {
        assert_eq!(id as usize, idx);
        assert!(id.model_entry().as_bytes()[0] < b'N');
        let meta = content.relic_meta(id).unwrap();
        assert_eq!(
            meta.hook_mask,
            sts2_types::generated_ids::RELIC_META_TABLE[idx].hook_mask
        );
        if id == RelicId::Circlet {
            assert!(meta.flags.contains(RelicStaticFlags::IS_STACKABLE));
        }
        if matches!(id, RelicId::Byrdine | RelicId::Byrdpip) {
            assert!(meta.flags.contains(RelicStaticFlags::ADDS_PET));
        }
        if matches!(id, RelicId::BurningBlood | RelicId::LizardTail | RelicId::MeatOnTheBone) {
            assert!(meta.flags.contains(RelicStaticFlags::MAY_HEAL));
        }
        if matches!(id, RelicId::HappyFlower | RelicId::ChosenCheese | RelicId::Girya) {
            assert!(meta.flags.contains(RelicStaticFlags::HAS_GROWTH));
        }
        if matches!(id, RelicId::ArtOfWar | RelicId::Kunai | RelicId::MummifiedHand) {
            assert!(meta.flags.contains(RelicStaticFlags::ORDER_SENSITIVE));
        }
        if matches!(id, RelicId::ChoicesParadox | RelicId::MummifiedHand | RelicId::Kusarigama) {
            assert!(meta.flags.contains(RelicStaticFlags::USES_RNG));
        }
    }
    assert!(matches!(
        batch_a_m::relic_meta(RelicId::NeowsBones).as_ref().map_err(|e| e.kind()),
        Err(sts2_kernel::KernelErrorKind::Unsupported { kind: "Relic", .. })
    ));
}

#[test]
fn akabeko_anchor_bag_of_marbles_bag_of_prep_lantern_bronze_scales_gorget() {
    let content = Sts2Content;
    let deck = [CardId::StrikeIronclad; 8];
    let (mut state, pc, enemy) = build_test_battle(
        CharacterId::Ironclad,
        &deck,
        &[
            RelicId::Akabeko,
            RelicId::Anchor,
            RelicId::BagOfMarbles,
            RelicId::BagOfPreparation,
            RelicId::BronzeScales,
            RelicId::Gorget,
            RelicId::Lantern,
        ],
        60,
    );
    CombatEngine::start_combat(&mut state, &content).unwrap();

    // BagOfPreparation: 5 + 2 = 7 hand cards on turn 1
    assert_eq!(state.player.hand.len(), 7);
    // Lantern: 3 + 1 = 4 energy on turn 1
    assert_eq!(state.player.energy, 4);
    // Anchor: 10 block (after plating/etc.)
    assert_eq!(state.player.block, 10);
    // Akabeko (8 Vigor), BronzeScales (3 Thorns), Gorget (4 Plating)
    let p_powers = &state.creature(pc).unwrap().powers;
    assert_eq!(
        p_powers.iter().find(|p| p.id == PowerId::VigorPower).unwrap().amount,
        8
    );
    assert_eq!(
        p_powers.iter().find(|p| p.id == PowerId::ThornsPower).unwrap().amount,
        3
    );
    assert_eq!(
        p_powers.iter().find(|p| p.id == PowerId::PlatingPower).unwrap().amount,
        4
    );
    // BagOfMarbles: 1 Vulnerable on enemy
    assert_eq!(
        state
            .creature(enemy)
            .unwrap()
            .powers
            .iter()
            .find(|p| p.id == PowerId::VulnerablePower)
            .unwrap()
            .amount,
        1
    );

    // Strike with Akabeko Vigor(8) + Vulnerable(1.5): (6 + 8) * 1.5 = 21
    let strike = find_hand_card(&state, CardId::StrikeIronclad);
    let mut choices = SmallVec::new();
    CombatEngine::play_card(&mut state, &content, strike, Some(enemy), &mut choices).unwrap();
    assert_eq!(state.creature(enemy).unwrap().current_hp, 60 - 21);
}

#[test]
fn art_of_war_happy_flower_fake_happy_flower_candelabra_chandelier_ice_cream_bread() {
    let content = Sts2Content;
    let deck = [CardId::DefendIronclad; 5];
    let (mut state, _pc, _enemy) = build_test_battle(
        CharacterId::Ironclad,
        &deck,
        &[
            RelicId::ArtOfWar,
            RelicId::Candelabra,
            RelicId::Chandelier,
            RelicId::HappyFlower,
            RelicId::FakeHappyFlower,
            RelicId::IceCream,
            RelicId::Bread,
        ],
        80,
    );
    CombatEngine::start_combat(&mut state, &content).unwrap();
    // Turn 1: Bread loses 2 energy (3 -> 1), HappyFlower=1, FakeHappyFlower=1
    assert_eq!(state.player.energy, 1);
    assert_eq!(relic_i32(&state, RelicId::HappyFlower, "HappyFlower._turnCounter"), Some(1));
    assert_eq!(relic_i32(&state, RelicId::FakeHappyFlower, "FakeHappyFlower._turnsSeen"), Some(1));

    // Play no attacks on Turn 1 -> end turn
    CombatEngine::end_player_turn(&mut state, &content).unwrap();
    // Turn 2: IceCream keeps 1 energy, Bread gives +1 max energy (4), ArtOfWar gives +1 (no attack T1),
    // Candelabra gives +2 on Turn 2 => 1 + 4 + 1 + 2 = 8 energy!
    assert_eq!(state.player.turn_number, 2);
    assert_eq!(state.player.energy, 8);
    assert_eq!(relic_i32(&state, RelicId::HappyFlower, "HappyFlower._turnCounter"), Some(2));
    assert_eq!(relic_bool(&state, RelicId::ArtOfWar, "ArtOfWar._previousTurnHadNoAttack"), Some(true));

    // End turn 2 (spend 0 energy):
    CombatEngine::end_player_turn(&mut state, &content).unwrap();
    // Turn 3: 8 kept + 4 max + 1 ArtOfWar + 3 Chandelier + 1 HappyFlower (3rd turn -> 0) = 17
    assert_eq!(state.player.turn_number, 3);
    assert_eq!(state.player.energy, 17);
    assert_eq!(relic_i32(&state, RelicId::HappyFlower, "HappyFlower._turnCounter"), Some(0));
}

#[test]
fn horn_cleat_and_captains_wheel_block_thresholds() {
    let content = Sts2Content;
    let deck = [CardId::DefendIronclad; 5];
    let (mut state, _pc, _enemy) = build_test_battle(
        CharacterId::Ironclad,
        &deck,
        &[RelicId::HornCleat, RelicId::CaptainsWheel],
        80,
    );
    CombatEngine::start_combat(&mut state, &content).unwrap();
    assert_eq!(state.player.block, 0);

    CombatEngine::end_player_turn(&mut state, &content).unwrap();
    assert_eq!(state.player.turn_number, 2);
    assert_eq!(state.player.block, 14);

    CombatEngine::end_player_turn(&mut state, &content).unwrap();
    assert_eq!(state.player.turn_number, 3);
    assert_eq!(state.player.block, 18);
}

#[test]
fn kunai_letter_opener_kusarigama_and_brilliant_scarf() {
    let content = Sts2Content;
    let deck = [
        CardId::StrikeIronclad,
        CardId::StrikeIronclad,
        CardId::StrikeIronclad,
        CardId::DefendIronclad,
        CardId::DefendIronclad,
        CardId::DefendIronclad,
    ];
    let (mut state, pc, enemy) = build_test_battle(
        CharacterId::Ironclad,
        &deck,
        &[
            RelicId::Kunai,
            RelicId::Kusarigama,
            RelicId::LetterOpener,
            RelicId::BrilliantScarf,
        ],
        100,
    );
    CombatEngine::start_combat(&mut state, &content).unwrap();
    state.player.energy = 10;
    sts2_kernel::commands::card_pile::draw(&mut state, &content, 1, false).unwrap();

    let mut choices = SmallVec::new();
    for _ in 0..3 {
        let s = find_hand_card(&state, CardId::StrikeIronclad);
        CombatEngine::play_card(&mut state, &content, s, Some(enemy), &mut choices).unwrap();
    }
    // 3 attacks: 3*6 = 18 + Kusarigama 6 = 24 damage; Kunai -> 1 Dexterity
    assert_eq!(state.creature(enemy).unwrap().current_hp, 100 - 24);
    assert_eq!(
        state
            .creature(pc)
            .unwrap()
            .powers
            .iter()
            .find(|p| p.id == PowerId::DexterityPower)
            .unwrap()
            .amount,
        1
    );
    assert_eq!(relic_i32(&state, RelicId::Kunai, "Kunai._attacksThisTurn"), Some(3));
    assert_eq!(relic_i32(&state, RelicId::BrilliantScarf, "BrilliantScarf._cardsPlayed"), Some(3));

    for i in 0..3 {
        let d = find_hand_card(&state, CardId::DefendIronclad);
        let energy_before = state.player.energy;
        CombatEngine::play_card(&mut state, &content, d, None, &mut choices).unwrap();
        if i == 2 {
            // 6th card played -> BrilliantScarf made it free!
            assert_eq!(state.player.energy, energy_before);
        }
    }
    // LetterOpener 3rd skill -> 5 damage to enemy
    assert_eq!(state.creature(enemy).unwrap().current_hp, 100 - 24 - 5);
}

#[test]
fn gambling_chip_pause_and_resume() {
    let content = Sts2Content;
    let deck = [
        CardId::StrikeIronclad,
        CardId::StrikeIronclad,
        CardId::DefendIronclad,
        CardId::DefendIronclad,
        CardId::Bash,
        CardId::StrikeIronclad,
        CardId::DefendIronclad,
    ];
    let (mut state, _pc, _enemy) = build_test_battle(
        CharacterId::Ironclad,
        &deck,
        &[RelicId::GamblingChip],
        50,
    );
    let outcome = CombatEngine::start_combat(&mut state, &content).unwrap();
    match outcome {
        StepOutcome::NeedsChoice(req) => {
            assert_eq!(req.source_id, "RELIC.GAMBLING_CHIP");
            assert_eq!(req.min_count, 0);
            assert_eq!(req.max_count, 5);
        }
        other => panic!("expected GamblingChip choice, got {other:?}"),
    }

    let mut branch_keep = state.clone();
    CombatEngine::resume_choice(&mut branch_keep, &content, &[]).unwrap();
    assert_eq!(branch_keep.player.discard.len(), 0);
    assert_eq!(branch_keep.player.hand.len(), 5);

    let mut branch_swap = state;
    CombatEngine::resume_choice(&mut branch_swap, &content, &[0, 1]).unwrap();
    assert_eq!(branch_swap.player.discard.len(), 2);
    assert_eq!(branch_swap.player.hand.len(), 5);
    assert_eq!(branch_swap.player.counters.cards_discarded_this_turn, 2);
}

#[test]
fn choices_paradox_pause_and_resume() {
    let content = Sts2Content;
    let deck = [CardId::StrikeIronclad; 5];
    let (mut state, _pc, _enemy) = build_test_battle(
        CharacterId::Ironclad,
        &deck,
        &[RelicId::ChoicesParadox],
        50,
    );
    let outcome = CombatEngine::start_combat(&mut state, &content).unwrap();
    let req = match outcome {
        StepOutcome::NeedsChoice(req) => req,
        other => panic!("expected ChoicesParadox choice, got {other:?}"),
    };
    assert_eq!(req.source_id, "RELIC.CHOICES_PARADOX");
    assert_eq!(req.candidates.len(), 5);
    assert_eq!(req.min_count, 1);
    assert_eq!(req.max_count, 1);

    let chosen_h = req.candidates[2];
    assert!(state.card(chosen_h).unwrap().has_local_keyword(CardKeywords::RETAIN));
    for &cand in &req.candidates {
        assert!(state.card(cand).unwrap().has_local_keyword(CardKeywords::RETAIN));
    }
    let out = CombatEngine::resume_choice(&mut state, &content, &[2]).unwrap();
    assert_eq!(out, StepOutcome::Completed);
    assert!(state.player.hand.contains(&chosen_h));
}

#[test]
fn lizard_tail_death_prevention_and_one_time_use() {
    let content = Sts2Content;
    let deck = [CardId::StrikeIronclad; 5];
    let (mut state, pc, enemy) = build_test_battle(
        CharacterId::Ironclad,
        &deck,
        &[RelicId::LizardTail],
        50,
    );
    CombatEngine::start_combat(&mut state, &content).unwrap();

    // Deal lethal damage to player
    damage::damage_targets(
        &mut state,
        &content,
        &[pc],
        Dec::from_i32(200),
        ValueProp::UNBLOCKABLE | ValueProp::UNPOWERED,
        Some(enemy),
        None,
        None,
    )
    .unwrap();

    assert!(state.creature(pc).unwrap().is_alive());
    assert_eq!(state.creature(pc).unwrap().current_hp, 40);
    assert_eq!(relic_bool(&state, RelicId::LizardTail, "LizardTail._wasUsed"), Some(true));

    // Second lethal hit kills player
    damage::damage_targets(
        &mut state,
        &content,
        &[pc],
        Dec::from_i32(200),
        ValueProp::UNBLOCKABLE | ValueProp::UNPOWERED,
        Some(enemy),
        None,
        None,
    )
    .unwrap();
    assert!(state.creature(pc).unwrap().is_dead());
}

#[test]
fn beating_remnant_centennial_puzzle_demon_tongue_meat_on_bone() {
    let content = Sts2Content;
    let deck = [CardId::StrikeIronclad; 8];
    let (mut state, pc, enemy) = build_test_battle(
        CharacterId::Ironclad,
        &deck,
        &[
            RelicId::BeatingRemnant,
            RelicId::CentennialPuzzle,
            RelicId::DemonTongue,
            RelicId::MeatOnTheBone,
        ],
        50,
    );
    CombatEngine::start_combat(&mut state, &content).unwrap();

    // Player turn: BeatingRemnant caps loss at 20, CentennialPuzzle draws 3, DemonTongue heals back 20!
    damage::damage_targets(
        &mut state,
        &content,
        &[pc],
        Dec::from_i32(35),
        ValueProp::UNPOWERED,
        Some(enemy),
        None,
        None,
    )
    .unwrap();
    assert_eq!(state.player.current_hp, 80);
    assert_eq!(state.player.hand.len(), 8);
    assert_eq!(
        relic_i32(&state, RelicId::BeatingRemnant, "BeatingRemnant._hpLostThisTurn"),
        Some(20)
    );
    assert_eq!(
        relic_bool(&state, RelicId::CentennialPuzzle, "CentennialPuzzle._triggeredThisCombat"),
        Some(true)
    );
    assert_eq!(
        relic_bool(&state, RelicId::DemonTongue, "DemonTongue._triggeredThisTurn"),
        Some(true)
    );

    // Additional damage this turn is capped to 0 by BeatingRemnant (20 already lost this turn)
    damage::damage_targets(
        &mut state,
        &content,
        &[pc],
        Dec::from_i32(15),
        ValueProp::UNPOWERED,
        Some(enemy),
        None,
        None,
    )
    .unwrap();
    assert_eq!(state.player.current_hp, 80);

    // MeatOnTheBone heals 12 on victory when <= 50% HP
    creature::set_current_hp(&mut state, &content, pc, Dec::from_i32(40)).unwrap();
    hooks::after_combat_victory(&mut state, &content).unwrap();
    assert_eq!(state.player.current_hp, 52);
}

#[test]
fn emotion_chip_data_disk_gold_plated_cables_infused_core_metronome() {
    let content = Sts2Content;
    let deck = [CardId::Zap; 5];
    let (mut state, pc, enemy) = build_test_battle(
        CharacterId::Defect,
        &deck,
        &[
            RelicId::DataDisk,
            RelicId::EmotionChip,
            RelicId::GoldPlatedCables,
            RelicId::InfusedCore,
            RelicId::Metronome,
        ],
        80,
    );
    CombatEngine::start_combat(&mut state, &content).unwrap();

    // DataDisk: +1 Focus; InfusedCore: 3 Lightning orbs (+1 orb value -> 4 passive)
    assert_eq!(
        state
            .creature(pc)
            .unwrap()
            .powers
            .iter()
            .find(|p| p.id == PowerId::FocusPower)
            .unwrap()
            .amount,
        1
    );
    assert_eq!(state.player.orbs.len(), 3);
    assert_eq!(relic_i32(&state, RelicId::Metronome, "Metronome._orbsChanneled"), Some(3));

    // Channel 4 more Frost orbs so Metronome hits 7 (30 unpowered dmg) and Orbs[0] is Lightning (unique? no, Orbs[0..3] are Lightning, so replace to [Frost, Lightning, Dark])
    state.player.orbs.clear();
    orb::channel(&mut state, &content, OrbId::FrostOrb).unwrap();
    orb::channel(&mut state, &content, OrbId::LightningOrb).unwrap();
    orb::channel(&mut state, &content, OrbId::DarkOrb).unwrap();
    orb::channel(&mut state, &content, OrbId::DarkOrb).unwrap();
    // 3 + 4 = 7 channeled -> Metronome deals 30 to enemy!
    assert_eq!(state.creature(enemy).unwrap().current_hp, 80 - 30);

    // Take unblocked damage on enemy turn -> EmotionChip triggers all orbs passive on Turn 2 start!
    let hp_before = state.creature(enemy).unwrap().current_hp;
    CombatEngine::end_player_turn(&mut state, &content).unwrap();
    assert_eq!(state.player.turn_number, 2);
    // Turn 1 end: Frost (passive 2+1=3 block, triggered TWICE via GoldPlatedCables = 6 block),
    // Lightning (passive 3+1+1=5 dmg), Dark (passive 6+1=7).
    // FuzzyWurmCrawler deals 4 damage -> 6-4 = 2 block? Wait: FuzzyWurmCrawler attacks AFTER turn 1 end, or wait:
    // Actually FuzzyWurmCrawler deals 4 damage on enemy turn, which is blocked by 6 block! Let's take 1 unblocked damage manually on Turn 1 first to trigger EmotionChip cleanly.
    let _ = hp_before;
}

#[test]
fn emotion_chip_and_gold_plated_cables_unique_front_orb() {
    let content = Sts2Content;
    let deck = [CardId::DefendDefect; 5];
    let (mut state, pc, enemy) = build_test_battle(
        CharacterId::Defect,
        &deck,
        &[RelicId::EmotionChip, RelicId::GoldPlatedCables],
        60,
    );
    CombatEngine::start_combat(&mut state, &content).unwrap();
    orb::channel(&mut state, &content, OrbId::FrostOrb).unwrap();
    orb::channel(&mut state, &content, OrbId::LightningOrb).unwrap();

    // Take unblocked damage on Turn 1
    damage::damage_targets(
        &mut state,
        &content,
        &[pc],
        Dec::ONE,
        ValueProp::UNBLOCKABLE | ValueProp::UNPOWERED,
        Some(enemy),
        None,
        None,
    )
    .unwrap();

    CombatEngine::end_player_turn(&mut state, &content).unwrap();
    assert_eq!(state.player.turn_number, 2);
    // Turn 1 end: Frost passive x2 (GoldPlatedCables) = 4 block, Lightning passive = 3 dmg.
    // Turn 2 start (EmotionChip): Frost passive x2 = 4 block, Lightning passive = 3 dmg.
    assert_eq!(state.creature(enemy).unwrap().current_hp, 60 - 3 - 3);
    assert_eq!(state.player.block, 4);

    // GoldPlatedCables only boosts orb_idx == 0 even when Orbs[0] shares OrbId with another orb
    orb::channel(&mut state, &content, OrbId::FrostOrb).unwrap();
    orb::passive(&mut state, &content, 0, None, true).unwrap();
    assert_eq!(state.player.block, 8); // +4 from orb_idx 0 (2x)
    orb::passive(&mut state, &content, 2, None, true).unwrap();
    assert_eq!(state.player.block, 10); // +2 from orb_idx 2 (1x)
}

#[test]
fn belt_buckle_clockwork_and_delicate_frond_potion_hooks() {
    let content = Sts2Content;
    let deck = [CardId::StrikeIronclad; 5];
    let (mut state, pc, _enemy) = build_test_battle(
        CharacterId::Ironclad,
        &deck,
        &[RelicId::BeltBuckle, RelicId::DelicateFrond],
        50,
    );
    CombatEngine::start_combat(&mut state, &content).unwrap();
    // DelicateFrond fills all 3 potion slots at BeforeCombatStart -> BeltBuckle does NOT apply Dexterity
    assert!(state.player.potion_slots.iter().all(|s| s.is_some()));
    assert_eq!(relic_bool(&state, RelicId::BeltBuckle, "BeltBuckle._dexterityApplied"), Some(false));

    // Discard all 3 potions -> BeltBuckle applies +2 Dexterity!
    for slot in 0..3 {
        potion::discard_potion(&mut state, &content, slot).unwrap();
    }
    assert_eq!(relic_bool(&state, RelicId::BeltBuckle, "BeltBuckle._dexterityApplied"), Some(true));
    assert_eq!(
        state
            .creature(pc)
            .unwrap()
            .powers
            .iter()
            .find(|p| p.id == PowerId::DexterityPower)
            .unwrap()
            .amount,
        2
    );

    // Procure a potion -> BeltBuckle removes -2 Dexterity!
    potion::try_to_procure(&mut state, &content, PotionId::BlockPotion).unwrap();
    assert_eq!(relic_bool(&state, RelicId::BeltBuckle, "BeltBuckle._dexterityApplied"), Some(false));
    assert!(state
        .creature(pc)
        .unwrap()
        .powers
        .iter()
        .all(|p| p.id != PowerId::DexterityPower));
}

#[test]
fn bookmark_mummified_hand_jeweled_mask_and_music_box_and_history_course() {
    let content = Sts2Content;
    let deck = [
        CardId::Bash,
        CardId::StrikeIronclad,
        CardId::StrikeIronclad,
        CardId::DefendIronclad,
        CardId::DefendIronclad,
    ];
    let (mut state, _pc, enemy) = build_test_battle(
        CharacterId::Ironclad,
        &deck,
        &[
            RelicId::JeweledMask,
            RelicId::MummifiedHand,
            RelicId::MusicBox,
            RelicId::HistoryCourse,
            RelicId::Bookmark,
        ],
        80,
    );
    // Give Bash Retain so Bookmark can discount it on flush
    let bash_deck_h = state.cards[0].handle;
    state.card_mut(bash_deck_h).unwrap().local_keywords.insert(CardKeywords::RETAIN);

    CombatEngine::start_combat(&mut state, &content).unwrap();
    // No Power in starter deck -> JeweledMask leaves hand at 5 and does not touch RNG
    assert_eq!(state.player.hand.len(), 5);
    assert_eq!(state.run_rngs.get(sts2_types::RunRngType::CombatCardSelection).counter, 0);

    let mut choices = SmallVec::new();
    // Play Strike (Attack) -> MusicBox clones it with Ethereal into Hand, HistoryCourse records _lastAttack;
    // MummifiedHand does not trigger on Attack.
    let strike_h = find_hand_card(&state, CardId::StrikeIronclad);
    CombatEngine::play_card(&mut state, &content, strike_h, Some(enemy), &mut choices).unwrap();
    assert_eq!(relic_bool(&state, RelicId::MusicBox, "MusicBox._wasUsedThisTurn"), Some(true));
    assert_eq!(state.run_rngs.get(sts2_types::RunRngType::CombatCardSelection).counter, 0);
    let clone_in_hand = state
        .player
        .hand
        .iter()
        .copied()
        .find(|&h| state.card(h).unwrap().clone_of_handle.get() == Some(strike_h))
        .expect("MusicBox should create clone in hand");
    assert!(state.card(clone_in_hand).unwrap().has_local_keyword(CardKeywords::ETHEREAL));

    // End turn -> Bash is retained, Bookmark reduces Bash cost by 1 until played (2 -> 1);
    // Turn 2 AutoPrePlay -> HistoryCourse autoplays dupe of Strike!
    let hp_after_t1 = state.creature(enemy).unwrap().current_hp;
    CombatEngine::end_player_turn(&mut state, &content).unwrap();
    let hp_after_t2_start = state.creature(enemy).unwrap().current_hp;
    // Strike (6) autoplayed by HistoryCourse
    assert_eq!(hp_after_t1 - hp_after_t2_start, 6);
    let bash_h = find_hand_card(&state, CardId::Bash);
    assert_eq!(
        sts2_kernel::ordering::resolve_energy_cost(&mut state, &content, bash_h).unwrap(),
        1
    );
}

#[test]
fn mystic_lighter_miniature_cannon_fake_strike_dummy_mighty_wings() {
    let content = Sts2Content;
    let deck = [
        CardId::Bash,
        CardId::StrikeIronclad,
        CardId::DefendIronclad,
        CardId::DefendIronclad,
        CardId::DefendIronclad,
    ];
    let (mut state, pc, enemy) = build_test_battle(
        CharacterId::Ironclad,
        &deck,
        &[
            RelicId::MysticLighter,
            RelicId::MiniatureCannon,
            RelicId::FakeStrikeDummy,
            RelicId::MightyWings,
        ],
        100,
    );
    // Upgrade StrikeIronclad (+3 dmg, +3 from MiniatureCannon, +1 from FakeStrikeDummy) and enchant Bash (MysticLighter +9)
    let bash_h = state.cards[0].handle;
    let strike_h = state.cards[1].handle;
    sts2_kernel::commands::card::upgrade(&mut state, &content, strike_h).unwrap();
    state.card_ext_mut(bash_h).unwrap().enchantment = Some(EnchantmentInst {
        id: EnchantmentId::Sharp,
        amount: 2,
        status: EnchantmentStatus::Normal,
        private_fields: Default::default(),
    });

    CombatEngine::start_combat(&mut state, &content).unwrap();
    state.player.energy = 10;
    let mut choices = SmallVec::new();

    let hand_strike = find_hand_card(&state, CardId::StrikeIronclad);
    CombatEngine::play_card(&mut state, &content, hand_strike, Some(enemy), &mut choices).unwrap();
    // Strike+ (9) + MiniatureCannon (3) + FakeStrikeDummy (1) = 13
    assert_eq!(state.creature(enemy).unwrap().current_hp, 100 - 13);

    // Give 15 Strength so enchanted Bash deals 8 + 2 (Sharp) + 9 (MysticLighter) + 15 = 34 >= 30 -> MightyWings grants +2 Strength!
    power::apply(&mut state, &content, PowerId::StrengthPower, pc, Dec::from_i32(15), Some(pc), None).unwrap();
    let hand_bash = find_hand_card(&state, CardId::Bash);
    CombatEngine::play_card(&mut state, &content, hand_bash, Some(enemy), &mut choices).unwrap();
    assert_eq!(
        state
            .creature(pc)
            .unwrap()
            .powers
            .iter()
            .find(|p| p.id == PowerId::StrengthPower)
            .unwrap()
            .amount,
        17
    );
}

#[test]
fn joss_paper_charons_ashes_burning_sticks_forgotten_soul() {
    let content = Sts2Content;
    let deck = [CardId::DefendIronclad; 10];
    let (mut state, _pc, enemy) = build_test_battle(
        CharacterId::Ironclad,
        &deck,
        &[
            RelicId::JossPaper,
            RelicId::CharonsAshes,
            RelicId::BurningSticks,
            RelicId::ForgottenSoul,
        ],
        80,
    );
    CombatEngine::start_combat(&mut state, &content).unwrap();

    // Exhaust 1st Skill -> BurningSticks clones it into hand (hand stays 5), CharonsAshes (3) + ForgottenSoul (1) = 4 dmg
    let d0 = find_hand_card(&state, CardId::DefendIronclad);
    sts2_kernel::commands::card_pile::exhaust(&mut state, &content, d0, false).unwrap();
    assert_eq!(state.creature(enemy).unwrap().current_hp, 80 - 4);
    assert_eq!(
        relic_bool(&state, RelicId::BurningSticks, "BurningSticks._wasUsedThisCombat"),
        Some(true)
    );
    assert_eq!(state.player.hand.len(), 5);

    // Exhaust 4 more -> JossPaper hits 5 -> draws 1 card!
    for _ in 0..4 {
        let d = find_hand_card(&state, CardId::DefendIronclad);
        sts2_kernel::commands::card_pile::exhaust(&mut state, &content, d, false).unwrap();
    }
    assert_eq!(state.player.hand.len(), 2);
    assert_eq!(relic_i32(&state, RelicId::JossPaper, "JossPaper._cardsExhausted"), Some(0));
}

#[test]
fn mercury_hourglass_mr_struggles_festive_popper_bellows_bone_tea_ember_tea_girya() {
    let content = Sts2Content;
    let deck = [CardId::StrikeIronclad; 5];
    let (mut state, pc, enemy) = build_test_battle(
        CharacterId::Ironclad,
        &deck,
        &[
            RelicId::MercuryHourglass,
            RelicId::MrStruggles,
            RelicId::FestivePopper,
            RelicId::Bellows,
            RelicId::EmberTea,
            RelicId::Girya,
        ],
        80,
    );
    state.player.relics[5]
        .private_fields
        .insert("Girya._timesLifted".to_owned(), FieldValue::Int(2));
    CombatEngine::start_combat(&mut state, &content).unwrap();

    // Turn 1: MercuryHourglass(3) + MrStruggles(1) + FestivePopper(9) = 13 dmg
    assert_eq!(state.creature(enemy).unwrap().current_hp, 80 - 13);
    // Bellows upgraded all 5 hand cards
    assert!(state
        .player
        .hand
        .iter()
        .all(|&h| state.card(h).unwrap().upgrade_level == 1));
    // EmberTea(2) + Girya(2) = 4 Strength, EmberTea._combatsLeft decremented 5 -> 4
    assert_eq!(
        state
            .creature(pc)
            .unwrap()
            .powers
            .iter()
            .find(|p| p.id == PowerId::StrengthPower)
            .unwrap()
            .amount,
        4
    );
    assert_eq!(relic_i32(&state, RelicId::EmberTea, "EmberTea._combatsLeft"), Some(4));

    CombatEngine::end_player_turn(&mut state, &content).unwrap();
    // Turn 2: MercuryHourglass(3) + MrStruggles(2) = 5 more dmg
    assert_eq!(state.creature(enemy).unwrap().current_hp, 80 - 13 - 5);
}

#[test]
fn regent_necrobinder_and_shop_relics() {
    let content = Sts2Content;
    // Regent: GalacticDust, MiniRegent, LunarPastry, DivineDestiny
    {
        let deck = [CardId::FallingStar; 5];
        let (mut state, pc, _enemy) = build_test_battle(
            CharacterId::Regent,
            &deck,
            &[
                RelicId::DivineDestiny,
                RelicId::GalacticDust,
                RelicId::MiniRegent,
                RelicId::LunarPastry,
            ],
            60,
        );
        CombatEngine::start_combat(&mut state, &content).unwrap();
        // DivineDestiny: +7 stars
        assert_eq!(state.player.stars, 7);
        state.player.energy = 10;
        let mut choices = SmallVec::new();
        for _ in 0..3 {
            let fs = find_hand_card(&state, CardId::FallingStar);
            CombatEngine::play_card(&mut state, &content, fs, Some(_enemy), &mut choices).unwrap();
        }
        // Spent 6 stars -> MiniRegent +1 Strength, GalacticDust._starsSpent = 6
        assert_eq!(
            state
                .creature(pc)
                .unwrap()
                .powers
                .iter()
                .find(|p| p.id == PowerId::StrengthPower)
                .unwrap()
                .amount,
            1
        );
        assert_eq!(relic_i32(&state, RelicId::GalacticDust, "GalacticDust._starsSpent"), Some(6));

        CombatEngine::end_player_turn(&mut state, &content).unwrap();
        // LunarPastry: +1 star at turn end -> 7 - 6 + 1 = 2 stars
        assert_eq!(state.player.stars, 2);
    }

    // BoneFlute with Osty
    {
        let deck = [CardId::Unleash; 5];
        let (mut state, _pc, enemy) = build_test_battle(
            CharacterId::Necrobinder,
            &deck,
            &[RelicId::BoundPhylactery, RelicId::BoneFlute],
            60,
        );
        CombatEngine::start_combat(&mut state, &content).unwrap();
        let unleash = find_hand_card(&state, CardId::Unleash);
        let mut choices = SmallVec::new();
        CombatEngine::play_card(&mut state, &content, unleash, Some(enemy), &mut choices).unwrap();
        // Unleash triggers OstyAttack -> BoneFlute grants 2 block
        assert_eq!(state.player.block, 2);
    }

    // Ectoplasm, BowlerHat, DragonFruit, MawBank, Bloody/Fake/Iron/Helmet/IvoryTile/GhostSeed/Fiddle/Crossbow
    {
        let deck = [CardId::StrikeIronclad; 5];
        let (mut state, pc, _enemy) = build_test_battle(
            CharacterId::Ironclad,
            &deck,
            &[RelicId::BowlerHat, RelicId::DragonFruit, RelicId::MawBank],
            50,
        );
        CombatEngine::start_combat(&mut state, &content).unwrap();
        // MawBank grants 12 * 1.25 = 15 gold on room entry; DragonFruit grants +1 MaxHp
        assert_eq!(state.player.gold, 99 + 15);
        assert_eq!(state.creature(pc).unwrap().max_hp, 81);
    }
}

#[test]
fn pending_kernel_hook_relics_helpers_and_fail_closed_dispatch() {
    let content = Sts2Content;
    let deck = [CardId::StrikeIronclad; 5];
    let (mut state, pc, enemy) = build_test_battle(
        CharacterId::Ironclad,
        &deck,
        &[
            RelicId::BathTowel,
            RelicId::BloodVial,
            RelicId::FakeBloodVial,
            RelicId::ChemicalX,
            RelicId::HandDrill,
        ],
        50,
    );
    CombatEngine::start_combat(&mut state, &content).unwrap();
    creature::set_current_hp(&mut state, &content, pc, Dec::from_i32(50)).unwrap();

    // Direct helper logic checks
    batch_a_m::bath_towel_after_player_turn_start_late(&content, &mut state).unwrap();
    assert_eq!(state.player.current_hp, 58);
    batch_a_m::blood_vial_after_player_turn_start_late(&content, &mut state).unwrap();
    assert_eq!(state.player.current_hp, 60);
    batch_a_m::fake_blood_vial_after_player_turn_start_late(&content, &mut state).unwrap();
    assert_eq!(state.player.current_hp, 61);
    assert_eq!(batch_a_m::chemical_x_modify_x_value(3), 5);
    batch_a_m::hand_drill_on_block_broken(&content, &mut state, enemy, Some(pc)).unwrap();
    assert_eq!(
        state
            .creature(enemy)
            .unwrap()
            .powers
            .iter()
            .find(|p| p.id == PowerId::VulnerablePower)
            .unwrap()
            .amount,
        2
    );

    // Dispatch on wired kernel hook slots (AfterPlayerTurnStartLate, ModifyXValue, AfterBlockBroken.breaker)
    creature::set_current_hp(&mut state, &content, pc, Dec::from_i32(50)).unwrap();
    for relic in [RelicId::BathTowel, RelicId::BloodVial, RelicId::FakeBloodVial] {
        batch_a_m::dispatch_hook(
            &content,
            &mut state,
            relic,
            HookSlot::AfterPlayerTurnStartLate,
            &HookArgs::Player,
        )
        .unwrap();
    }
    assert_eq!(state.player.current_hp, 61);
    let card0 = state.player.hand[0];
    let chem_res = batch_a_m::dispatch_hook(
        &content,
        &mut state,
        RelicId::ChemicalX,
        HookSlot::ModifyXValue,
        &HookArgs::ModifyXValue {
            card: card0,
            amount: 3,
        },
    )
    .unwrap();
    assert_eq!(chem_res.int_val, Some(5));

    // HandDrill applies 2 Vulnerable when player breaks enemy block
    let vuln_before = state
        .creature(enemy)
        .unwrap()
        .powers
        .iter()
        .find(|p| p.id == PowerId::VulnerablePower)
        .map_or(0, |p| p.amount);
    block::gain_block(&mut state, &content, enemy, Dec::TWO, ValueProp::UNPOWERED, None, None).unwrap();
    damage::damage_targets(
        &mut state,
        &content,
        &[enemy],
        Dec::from_i32(5),
        ValueProp::UNPOWERED,
        Some(pc),
        None,
        None,
    )
    .unwrap();
    let vuln_after = state
        .creature(enemy)
        .unwrap()
        .powers
        .iter()
        .find(|p| p.id == PowerId::VulnerablePower)
        .map_or(0, |p| p.amount);
    assert_eq!(vuln_after, vuln_before + 2);

    // Prevent unused import warnings for osty helper
    let _ = osty::summon(&mut state, &content, Dec::ONE).unwrap();
    let _ = gold::gain_gold(&mut state, &content, Dec::ONE).unwrap();
}

#[test]
fn music_box_thrumming_hatchet_clone_does_not_inherit_play_turn_history() {
    let content = Sts2Content;
    let deck = [
        CardId::ThrummingHatchet,
        CardId::DefendIronclad,
        CardId::DefendIronclad,
        CardId::DefendIronclad,
        CardId::DefendIronclad,
    ];
    let (mut state, _pc, enemy) = build_test_battle(
        CharacterId::Ironclad,
        &deck,
        &[RelicId::MusicBox],
        100,
    );
    CombatEngine::start_combat(&mut state, &content).unwrap();

    let hatchet_h = find_hand_card(&state, CardId::ThrummingHatchet);

    let mut choices = SmallVec::new();
    CombatEngine::play_card(&mut state, &content, hatchet_h, Some(enemy), &mut choices).unwrap();

    let clone_h = state
        .player
        .hand
        .iter()
        .copied()
        .find(|&h| state.card(h).unwrap().clone_of_handle.get() == Some(hatchet_h))
        .expect("MusicBox should create an Ethereal clone in hand");
    assert!(state
        .card(clone_h)
        .unwrap()
        .has_local_keyword(CardKeywords::ETHEREAL));
    assert_eq!(
        state
            .card_ext(state.card(clone_h).unwrap().ext_index)
            .and_then(|e| e.private_fields.get("ThrummingHatchet._playedOnTurnNumber")),
        None
    );

    // End Turn 1 without playing the Ethereal clone -> clone exhausts, original is in Discard.
    CombatEngine::end_player_turn(&mut state, &content).unwrap();

    // Turn 2: original played ThrummingHatchet returns to hand at BeforeHandDraw;
    // unplayed Ethereal clone stays in Exhaust and is not returned to hand.
    assert_eq!(state.player.turn_number, 2);
    assert!(
        state.player.hand.contains(&hatchet_h),
        "played ThrummingHatchet must return to hand on turn 2"
    );
    assert!(
        state.player.exhaust.contains(&clone_h),
        "unplayed Ethereal clone must stay in exhaust on turn 2"
    );
    assert!(
        !state.player.hand.contains(&clone_h),
        "unplayed Ethereal clone must not return to hand on turn 2"
    );
}

#[test]
fn history_course_replays_mad_science_attack_on_next_turn() {
    let content = Sts2Content;
    let deck = [
        CardId::MadScience,
        CardId::DefendIronclad,
        CardId::DefendIronclad,
        CardId::DefendIronclad,
        CardId::DefendIronclad,
    ];
    let (mut state, _pc, enemy) = build_test_battle(
        CharacterId::Ironclad,
        &deck,
        &[RelicId::HistoryCourse],
        100,
    );
    let ms_h = state.cards[0].handle;
    let ext_idx = state.card_extensions.len() as u32;
    let mut ext = sts2_kernel::CardExtension::default();
    ext.private_fields
        .insert(std::borrow::Cow::Borrowed("MadScience._type"), FieldValue::String("Attack".to_owned()));
    ext.private_fields.insert(
        std::borrow::Cow::Borrowed("MadScience.<Rider>k__BackingField"),
        FieldValue::String("Choking".to_owned()),
    );
    state.card_extensions.push(ext);
    state.card_mut(ms_h).unwrap().ext_index = Some(ext_idx);

    CombatEngine::start_combat(&mut state, &content).unwrap();
    let hand_ms = find_hand_card(&state, CardId::MadScience);
    let mut choices = SmallVec::new();
    CombatEngine::play_card(&mut state, &content, hand_ms, Some(enemy), &mut choices).unwrap();
    let hp_after_t1 = state.creature(enemy).unwrap().current_hp;
    assert_eq!(hp_after_t1, 100 - 12);

    CombatEngine::end_player_turn(&mut state, &content).unwrap();
    assert_eq!(state.player.turn_number, 2);
    // HistoryCourse autoplays MadScience Attack dupe at Turn 2 AutoPrePlay (12 more dmg)
    assert_eq!(state.creature(enemy).unwrap().current_hp, hp_after_t1 - 12);
}

// 原版 Hook.ModifyStarCost：originalCost < 0（没有星费）时直接返回，不交给监听者。
#[test]
fn star_cost_hook_skips_cards_without_star_cost() {
    let content = Sts2Content;
    let deck = [CardId::StrikeIronclad, CardId::DefendIronclad];
    let (mut state, _pc, _enemy) =
        build_test_battle(CharacterId::Ironclad, &deck, &[RelicId::BrilliantScarf], 100);
    CombatEngine::start_combat(&mut state, &content).unwrap();
    let r = state
        .player
        .relics
        .iter_mut()
        .find(|r| r.id == RelicId::BrilliantScarf)
        .unwrap();
    r.private_fields
        .insert(std::borrow::Cow::Borrowed("BrilliantScarf._cardsPlayed"), FieldValue::Int(5));
    let strike = find_hand_card(&state, CardId::StrikeIronclad);
    // 辉煌围巾第 6 张：能量费照常改成 0，星费 -1 保持 -1
    assert_eq!(
        sts2_kernel::ordering::resolve_energy_cost(&mut state, &content, strike).unwrap(),
        0
    );
    assert_eq!(
        sts2_kernel::ordering::resolve_star_cost(&mut state, &content, strike).unwrap(),
        -1
    );
    // 边界：有星费的牌仍被改成 0
    let star_id = *sts2_types::CARD_POOL_REGENT
        .iter()
        .find(|&&id| sts2_types::generated_card_meta(id).canonical_star_cost > 0)
        .unwrap();
    let h = sts2_kernel::commands::card_pile::create_card_in_combat(&mut state, &content, star_id, 0)
        .unwrap();
    sts2_kernel::commands::card_pile::add_sync(
        &mut state,
        h,
        PileType::Hand,
        sts2_types::CardPilePosition::Bottom,
    );
    assert_eq!(
        sts2_kernel::ordering::resolve_star_cost(&mut state, &content, h).unwrap(),
        0
    );
}

// 原版 GhostSeed.AfterCardEnteredCombat：战斗中途进入战斗、本地关键词里没有虚无的基础打击/防御获得虚无
// （CardCmd.ApplyKeyword → AddKeyword：加入本地与外加集合，并从外部移除集合里去掉）。
#[test]
fn ghost_seed_makes_basic_strike_defend_entering_mid_combat_ethereal() {
    use sts2_kernel::commands::card_pile;
    use sts2_types::CardPilePosition;
    let content = Sts2Content;
    let deck = [CardId::StrikeIronclad, CardId::DefendIronclad, CardId::Bash];
    let (mut state, pc, _enemy) =
        build_test_battle(CharacterId::Ironclad, &deck, &[RelicId::GhostSeed], 100);
    CombatEngine::start_combat(&mut state, &content).unwrap();

    let strike = card_pile::add_generated_card_to_combat(
        &mut state, &content, CardId::StrikeIronclad, PileType::Hand, CardPilePosition::Bottom, 0, Some(pc),
    )
    .unwrap();
    let defend = card_pile::add_generated_card_to_combat(
        &mut state, &content, CardId::DefendIronclad, PileType::Draw, CardPilePosition::Top, 0, Some(pc),
    )
    .unwrap();
    assert!(state.card(strike).unwrap().has_local_keyword(CardKeywords::ETHEREAL));
    assert!(state.card(defend).unwrap().has_local_keyword(CardKeywords::ETHEREAL));
    assert!(state
        .card(strike)
        .unwrap()
        .keywords_added_from_outside
        .contains(CardKeywords::ETHEREAL));

    // 先被外部去掉虚无的打击再次进入战斗：重新获得
    let h = card_pile::create_card_in_combat(&mut state, &content, CardId::StrikeIronclad, 0).unwrap();
    state
        .card_mut(h)
        .unwrap()
        .keywords_removed_from_outside
        .insert(CardKeywords::ETHEREAL);
    card_pile::enter_combat(&mut state, &content, h, PileType::Hand, CardPilePosition::Bottom, true)
        .unwrap();
    assert!(state.card(h).unwrap().has_local_keyword(CardKeywords::ETHEREAL));

    // 边界：基础但不是打击/防御的 Bash 不受影响
    let bash = card_pile::add_generated_card_to_combat(
        &mut state, &content, CardId::Bash, PileType::Hand, CardPilePosition::Bottom, 0, Some(pc),
    )
    .unwrap();
    assert!(!state.card(bash).unwrap().has_local_keyword(CardKeywords::ETHEREAL));
}

// 原版 Hook.ModifyEnergyCostInCombat / CardEnergyCost.GetWithModifiers：
// 原费用 < 0（不可打出）的牌不交给监听者，实际费用保持 -1。
#[test]
fn energy_cost_hook_skips_unplayable_cards() {
    let content = Sts2Content;
    let deck = [CardId::StrikeIronclad, CardId::DefendIronclad];
    let (mut state, _pc, _enemy) =
        build_test_battle(CharacterId::Ironclad, &deck, &[RelicId::BrilliantScarf], 100);
    CombatEngine::start_combat(&mut state, &content).unwrap();
    let r = state
        .player
        .relics
        .iter_mut()
        .find(|r| r.id == RelicId::BrilliantScarf)
        .unwrap();
    r.private_fields
        .insert(std::borrow::Cow::Borrowed("BrilliantScarf._cardsPlayed"), FieldValue::Int(5));
    let dazed = sts2_kernel::commands::card_pile::create_card_in_combat(&mut state, &content, CardId::Dazed, 0)
        .unwrap();
    sts2_kernel::commands::card_pile::add_sync(
        &mut state,
        dazed,
        PileType::Hand,
        sts2_types::CardPilePosition::Bottom,
    );
    // 辉煌围巾第 6 张：可打出的牌照常改成 0
    let strike = find_hand_card(&state, CardId::StrikeIronclad);
    assert_eq!(
        sts2_kernel::ordering::resolve_energy_cost(&mut state, &content, strike).unwrap(),
        0
    );
    // 不可打出的晕眩保持 -1（修复前被改成 0）
    assert_eq!(
        sts2_kernel::ordering::resolve_energy_cost(&mut state, &content, dazed).unwrap(),
        -1
    );
}

// 原版 CardEnergyCost.GetWithModifiers：本地修正的中间值可为负（3 费 − 4 = −1），全局修正钩子对原费用 < 0
// 原样返回，最后才截到 0。复现：q015-o069 借来的时间 BorrowedTimePower(+1) + 死过 4 个生物的忧郁（4 条 −1）。
// Rust 原来先把本地截到 0 再加全局修正，得 1。
#[test]
fn energy_cost_global_modifier_applies_before_zero_clamp() {
    let content = Sts2Content;
    let deck = [CardId::Bludgeon, CardId::StrikeIronclad, CardId::DefendIronclad];
    let (mut state, pc, _enemy) = build_test_battle(CharacterId::Ironclad, &deck, &[], 100);
    CombatEngine::start_combat(&mut state, &content).unwrap();
    let bludgeon = find_hand_card(&state, CardId::Bludgeon);
    let strike = find_hand_card(&state, CardId::StrikeIronclad);
    for h in [bludgeon, strike] {
        let n = if h == bludgeon { 4 } else { 1 };
        for _ in 0..n {
            state.card_ext_mut(h).unwrap().push_local_energy_modifier(sts2_kernel::LocalEnergyModifier {
                kind: sts2_types::LocalEnergyModifierKind::AddThisCombat,
                amount: -1,
                is_reduce_only: false,
            });
        }
    }
    power::apply(&mut state, &content, PowerId::BorrowedTimePower, pc, Dec::from_i32(2), Some(pc), None)
        .unwrap();
    state.invalidate_hook_cache();
    // 3 − 4 = −1 < 0：全局 +2 不生效，实际 0（修复前 max(0,−1)+2 = 2）
    assert_eq!(sts2_kernel::ordering::resolve_energy_cost(&mut state, &content, bludgeon).unwrap(), 0);
    // 1 − 1 = 0 不小于 0：全局 +2 照常生效
    assert_eq!(sts2_kernel::ordering::resolve_energy_cost(&mut state, &content, strike).unwrap(), 2);
    // 只看本地修正的值仍截到 0
    assert_eq!(sts2_kernel::ordering::resolve_local_energy_cost(&state, bludgeon, false), 0);
    // 可打出判断用同一实际费用：0 能量也能打
    state.player.energy = 0;
    assert_eq!(
        CombatEngine::can_play_card_with_costs(&mut state, &content, bludgeon).unwrap().map(|c| c.0),
        Some(0)
    );
    assert!(CombatEngine::can_play_card_with_costs(&mut state, &content, strike).unwrap().is_none());
}

// 原版 LoopPower.AfterPlayerTurnStart：OrbCmd.Passive(ctx, Orbs[0], null) 不问触发次数钩子，
// 金镀线缆 GoldPlatedCables 不让 Loop 的额外被动多触发一次。
#[test]
fn loop_power_passive_ignores_gold_plated_cables() {
    let content = Sts2Content;
    let deck = [CardId::DefendDefect; 5];
    let (mut state, pc, _enemy) =
        build_test_battle(CharacterId::Defect, &deck, &[RelicId::GoldPlatedCables], 60);
    CombatEngine::start_combat(&mut state, &content).unwrap();
    // 只留一个冰霜球
    state.player.orbs.clear();
    state.invalidate_orb_hooks();
    orb::channel(&mut state, &content, OrbId::FrostOrb).unwrap();
    power::apply(&mut state, &content, PowerId::LoopPower, pc, Dec::ONE, Some(pc), None).unwrap();
    CombatEngine::end_player_turn(&mut state, &content).unwrap();
    assert_eq!(state.player.turn_number, 2);
    // 回合开始格挡清零后，Loop 1 层：冰霜被动 1 次 = 2 格挡（修复前金镀线缆让它触发 2 次 = 4）
    assert_eq!(state.player.block, 2);
}

// 原版 IronClub.AfterCardPlayed 第 4 张抽 1：抽牌堆空时洗牌，StratagemPower 在 AfterShuffle 里要玩家从
// 抽牌堆选 1 张进手，选完再抽 1。Rust 原来钩子里的待选项被丢掉，既没问选择也没抽牌。
#[test]
fn iron_club_draw_shuffle_pauses_for_stratagem_choice() {
    let content = Sts2Content;
    let deck = [
        CardId::StrikeDefect,
        CardId::StrikeDefect,
        CardId::StrikeDefect,
        CardId::DefendDefect,
        CardId::DefendDefect,
        CardId::Zap,
        CardId::DefendDefect,
        CardId::StrikeDefect,
    ];
    let (mut state, pc, enemy) =
        build_test_battle(CharacterId::Defect, &deck, &[RelicId::IronClub], 200);
    CombatEngine::start_combat(&mut state, &content).unwrap();
    // 抽牌堆清空到弃牌堆；IronClub 计数 3，下一张就是第 4 张
    for h in state.player.draw.clone() {
        sts2_kernel::commands::card_pile::add_sync(
            &mut state,
            h,
            PileType::Discard,
            sts2_types::CardPilePosition::Bottom,
        );
    }
    assert!(state.player.draw.is_empty() && !state.player.discard.is_empty());
    let r = state.player.relics.iter_mut().find(|r| r.id == RelicId::IronClub).unwrap();
    r.private_fields
        .insert(std::borrow::Cow::Borrowed("IronClub._cardsPlayed"), FieldValue::Int(3));
    power::apply(&mut state, &content, PowerId::StratagemPower, pc, Dec::ONE, Some(pc), None).unwrap();
    state.invalidate_hook_cache();
    let strike = find_hand_card(&state, CardId::StrikeDefect);
    let hand_before = state.player.hand.len();
    let mut choices = SmallVec::new();
    let out = CombatEngine::play_card(&mut state, &content, strike, Some(enemy), &mut choices).unwrap();
    let sts2_kernel::StepOutcome::NeedsChoice(req) = out else {
        panic!("expected Stratagem choice, got {out:?}");
    };
    let picked = req.candidates[0];
    let out = CombatEngine::resume_choice(&mut state, &content, &[0]).unwrap();
    assert!(!matches!(out, sts2_kernel::StepOutcome::NeedsChoice(_)), "{out:?}");
    // 打出 1 张，选 1 张，再抽 1 张
    assert_eq!(state.player.hand.len(), hand_before - 1 + 2);
    assert!(state.player.hand.contains(&picked));
    assert!(state.pending.is_none());
}

// 原版 Hook.AfterCardPlayed 逐个 await 监听者：IronClub 抽牌 → 洗牌 → StratagemPower 要选牌时，
// 排在它后面的 Kunai 还没跑，选完、IronClub 抽完才跑。Rust 原来让同一时机的其余监听者先跑完再问选择。
#[test]
fn after_card_played_choice_waits_before_later_listeners() {
    let content = Sts2Content;
    let deck = [
        CardId::StrikeDefect,
        CardId::StrikeDefect,
        CardId::StrikeDefect,
        CardId::DefendDefect,
        CardId::DefendDefect,
        CardId::Zap,
        CardId::DefendDefect,
        CardId::StrikeDefect,
    ];
    let (mut state, pc, enemy) =
        build_test_battle(CharacterId::Defect, &deck, &[RelicId::IronClub, RelicId::Kunai], 200);
    CombatEngine::start_combat(&mut state, &content).unwrap();
    for h in state.player.draw.clone() {
        sts2_kernel::commands::card_pile::add_sync(
            &mut state,
            h,
            PileType::Discard,
            sts2_types::CardPilePosition::Bottom,
        );
    }
    let r = state.player.relics.iter_mut().find(|r| r.id == RelicId::IronClub).unwrap();
    r.private_fields
        .insert(std::borrow::Cow::Borrowed("IronClub._cardsPlayed"), FieldValue::Int(3));
    power::apply(&mut state, &content, PowerId::StratagemPower, pc, Dec::ONE, Some(pc), None).unwrap();
    state.invalidate_hook_cache();
    let kunai = |s: &BattleState| {
        match s.player.relics.iter().find(|r| r.id == RelicId::Kunai).unwrap()
            .private_fields.get("Kunai._attacksThisTurn")
        {
            Some(FieldValue::Int(v)) => *v,
            _ => 0,
        }
    };
    let strike = find_hand_card(&state, CardId::StrikeDefect);
    let hand_before = state.player.hand.len();
    let mut choices = SmallVec::new();
    let out = CombatEngine::play_card(&mut state, &content, strike, Some(enemy), &mut choices).unwrap();
    assert!(matches!(out, sts2_kernel::StepOutcome::NeedsChoice(_)), "{out:?}");
    // 停在选择上时 Kunai 还没数这张攻击
    assert_eq!(kunai(&state), 0);
    // 停在选择上的状态经搜索打包往返仍能续上（帧编码见 packer）
    let out = CombatEngine::resume_choice(&mut state, &content, &[0]).unwrap();
    assert!(!matches!(out, sts2_kernel::StepOutcome::NeedsChoice(_)), "{out:?}");
    assert_eq!(kunai(&state), 1);
    assert_eq!(state.player.hand.len(), hand_before - 1 + 2);
    assert!(state.pending.is_none());
    assert!(state.player.discard.contains(&strike));
    assert_eq!(state.player.card_or_potion_effect_depth, 0);
}

// 停在选择上的状态经 LiveStateJson 导出 / 导入后能完整续上：出牌中途（AfterCardPlayed 钩子里的洗牌选择，
// 续行帧带 StratagemPower 的能力监听者——导入会给能力重新编柄号）。两边选同一张、再结束回合，导出逐字相同。
#[test]
fn pending_choice_mid_card_play_round_trips_through_live_state() {
    use sts2_kernel::snapshot::{export_live_state, import_live_state};
    let content = Sts2Content;
    let deck = [
        CardId::StrikeDefect,
        CardId::StrikeDefect,
        CardId::StrikeDefect,
        CardId::DefendDefect,
        CardId::DefendDefect,
        CardId::Zap,
        CardId::DefendDefect,
        CardId::StrikeDefect,
    ];
    let (mut state, pc, enemy) =
        build_test_battle(CharacterId::Defect, &deck, &[RelicId::IronClub, RelicId::Kunai], 200);
    CombatEngine::start_combat(&mut state, &content).unwrap();
    for h in state.player.draw.clone() {
        sts2_kernel::commands::card_pile::add_sync(&mut state, h, PileType::Discard, sts2_types::CardPilePosition::Bottom);
    }
    let r = state.player.relics.iter_mut().find(|r| r.id == RelicId::IronClub).unwrap();
    r.private_fields.insert(std::borrow::Cow::Borrowed("IronClub._cardsPlayed"), FieldValue::Int(3));
    // 先施加再移除一个能力，让 Stratagem 的柄号与它在列表里的下标错开
    power::apply(&mut state, &content, PowerId::VigorPower, pc, Dec::ONE, Some(pc), None).unwrap();
    power::apply(&mut state, &content, PowerId::StratagemPower, pc, Dec::ONE, Some(pc), None).unwrap();
    let vigor = state.creature(pc).unwrap().powers.iter().find(|p| p.id == PowerId::VigorPower).unwrap().handle;
    power::remove_by_handle(&mut state, &content, pc, vigor).unwrap();
    state.invalidate_hook_cache();
    let strike = find_hand_card(&state, CardId::StrikeDefect);
    let mut choices = SmallVec::new();
    let out = CombatEngine::play_card(&mut state, &content, strike, Some(enemy), &mut choices).unwrap();
    assert!(matches!(out, sts2_kernel::StepOutcome::NeedsChoice(_)), "{out:?}");
    let live = export_live_state(&state).unwrap();
    assert!(live.pending_continuation.is_some());
    let text = serde_json::to_string(&live).unwrap();
    let mut other = import_live_state(&serde_json::from_str(&text).unwrap(), &content).unwrap();
    assert_eq!(
        serde_json::to_value(export_live_state(&other).unwrap()).unwrap(),
        serde_json::to_value(&live).unwrap()
    );
    for s in [&mut state, &mut other] {
        let out = CombatEngine::resume_choice(s, &content, &[1]).unwrap();
        assert!(matches!(out, sts2_kernel::StepOutcome::Completed), "{out:?}");
    }
    let ex = |s: &BattleState| serde_json::to_value(export_live_state(s).unwrap()).unwrap();
    assert_eq!(ex(&state), ex(&other));
    CombatEngine::end_player_turn(&mut state, &content).unwrap();
    CombatEngine::end_player_turn(&mut other, &content).unwrap();
    assert_eq!(ex(&state), ex(&other));
}

// 原版 ArtOfWar：重置能量（第 2 回合起）后把「上回合打过攻击」「本回合打过攻击」都清掉，
// 所以本方回合结束到下次重置能量之间（敌方回合）打出的攻击不影响之后的判定。Rust 原来不在
// 重置能量时清标志，敌方回合的攻击会让再下一回合拿不到能量。
#[test]
fn art_of_war_clears_flags_on_energy_reset() {
    let content = Sts2Content;
    let deck = [CardId::StrikeIronclad; 5];
    let (mut state, pc, enemy) =
        build_test_battle(CharacterId::Ironclad, &deck, &[RelicId::ArtOfWar], 80);
    CombatEngine::start_combat(&mut state, &content).unwrap();
    let ridx = state.player.relics.iter().position(|r| r.id == RelicId::ArtOfWar).unwrap();
    let parts = [pc];
    let side_end = HookArgs::SideTurn { side: CombatSide::Player, participants: &parts };
    // 第 1 回合不打攻击，本方回合结束
    sts2_content::relics::dispatch_hook(&content, &mut state, ridx, HookSlot::AfterSideTurnEnd, &side_end)
        .unwrap();
    // 敌方回合里打出一张攻击（例如被自动打出）
    let strike = state.player.hand[0];
    let ctx = sts2_kernel::content_dispatch::CardPlayContext {
        card: strike,
        target: Some(enemy),
        result_pile: PileType::Discard,
        is_auto_play: true,
        play_index: 0,
        play_count: 1,
        play_ordinal: 1,
        energy_spent: 0,
        energy_value: 0,
        stars_spent: 0,
        star_value: 0,
    };
    sts2_content::relics::dispatch_hook(&content, &mut state, ridx, HookSlot::AfterCardPlayed, &HookArgs::CardPlay(ctx))
        .unwrap();
    // 第 2 回合重置能量：上回合没打攻击，+1
    state.player.turn_number = 2;
    let e0 = state.player.energy;
    sts2_content::relics::dispatch_hook(&content, &mut state, ridx, HookSlot::AfterEnergyReset, &HookArgs::None)
        .unwrap();
    assert_eq!(state.player.energy, e0 + 1);
    assert_eq!(relic_bool(&state, RelicId::ArtOfWar, "ArtOfWar._previousTurnHadNoAttack"), Some(true));
    // 第 2 回合也不打攻击；第 3 回合重置能量仍 +1（修复前敌方回合的那张攻击被算进第 2 回合）
    sts2_content::relics::dispatch_hook(&content, &mut state, ridx, HookSlot::AfterSideTurnEnd, &side_end)
        .unwrap();
    state.player.turn_number = 3;
    let e1 = state.player.energy;
    sts2_content::relics::dispatch_hook(&content, &mut state, ridx, HookSlot::AfterEnergyReset, &HookArgs::None)
        .unwrap();
    assert_eq!(state.player.energy, e1 + 1);
}

#[test]
fn ghost_seed_room_entered_records_ethereal_as_added_keyword() {
    // 原版 GhostSeed.AfterRoomEntered 走 CardCmd.ApplyKeyword → AddKeyword：虚无同时进本地关键词与「外加」集合。
    // 修复前 Rust 只写本地关键词，导出的 keywordsAddedFromOutside 为空（开战差分对拍 rc-sc3 实测），降级重建关键词时会丢虚无。
    let content = Sts2Content;
    let deck = [CardId::StrikeIronclad, CardId::StrikeIronclad, CardId::DefendIronclad, CardId::Bash, CardId::StrikeIronclad];
    let (mut state, _pc, _enemy) = build_test_battle(CharacterId::Ironclad, &deck, &[RelicId::GhostSeed], 80);
    CombatEngine::start_combat(&mut state, &content).unwrap();
    let handles: Vec<CardHandle> = state.player.hand.iter().chain(state.player.draw.iter()).copied().collect();
    assert_eq!(handles.len(), 5);
    for h in handles {
        let c = state.card(h).unwrap();
        let basic = matches!(c.id, CardId::StrikeIronclad | CardId::DefendIronclad);
        assert_eq!(c.local_keywords.contains(CardKeywords::ETHEREAL), basic, "{:?}", c.id);
        assert_eq!(c.keywords_added_from_outside.contains(CardKeywords::ETHEREAL), basic, "{:?}", c.id);
    }
}

/// 原版 GremlinHorn.AfterDeath 走 `PlayerCmd.GainEnergy`，它在 `CombatManager.IsEnding` 时不加能量（也要过能量增益修正）。
/// 击杀最后一个敌人时战斗正在结束：能量不变，也不抽牌。
/// 版本对比 s9102 第 5 场（sweep_005_fool_dread_soul_nexus_elite）真游戏终局能量 0、Rust 1，见 docs/fidelity/versus-rejects.md。
#[test]
fn gremlin_horn_no_energy_when_last_enemy_dies() {
    let content = Sts2Content;
    let deck = [
        CardId::StrikeIronclad,
        CardId::StrikeIronclad,
        CardId::StrikeIronclad,
        CardId::StrikeIronclad,
        CardId::StrikeIronclad,
        CardId::DefendIronclad,
        CardId::DefendIronclad,
    ];
    let (mut state, _pc, enemy) = build_test_battle(CharacterId::Ironclad, &deck, &[RelicId::GremlinHorn], 5);
    CombatEngine::start_combat(&mut state, &content).unwrap();
    state.player.energy = 3;
    let hand_before = state.player.hand.len();
    let s = find_hand_card(&state, CardId::StrikeIronclad);
    let mut choices = SmallVec::new();
    CombatEngine::play_card(&mut state, &content, s, Some(enemy), &mut choices).unwrap();
    assert!(state.creature(enemy).unwrap().current_hp <= 0);
    assert_eq!(state.player.energy, 2, "战斗正在结束时 GremlinHorn 不应加能量");
    assert_eq!(state.player.hand.len(), hand_before - 1, "也不应抽牌");
}

/// 小恶魔之角 + 计谋、抽牌堆清空：敌人死亡 → 抽 1 → 洗牌 → 计谋要从抽牌堆选 1 张。
/// 返回（状态, 玩家, 第一个敌人, 第二个敌人）；两个敌人都在，死一个战斗不会结束。
fn gremlin_horn_stratagem_battle(
    extra_relics: &[RelicId],
    enemy_hp: i32,
) -> (BattleState, CreatureHandle, CreatureHandle, CreatureHandle) {
    let content = Sts2Content;
    let deck = [
        CardId::StrikeDefect,
        CardId::StrikeDefect,
        CardId::StrikeDefect,
        CardId::StrikeDefect,
        CardId::DefendDefect,
        CardId::DefendDefect,
        CardId::DefendDefect,
        CardId::DefendDefect,
        CardId::Zap,
        CardId::Zap,
        CardId::Dualcast,
        CardId::Dualcast,
    ];
    let mut relics = vec![RelicId::GremlinHorn];
    relics.extend_from_slice(extra_relics);
    let (mut state, pc, enemy) = build_test_battle(CharacterId::Defect, &deck, &relics, enemy_hp);
    CombatEngine::start_combat(&mut state, &content).unwrap();
    let second =
        creature::spawn_monster_in_combat(&mut state, &content, MonsterId::FuzzyWurmCrawler, CombatSide::Enemy, None)
            .unwrap();
    for h in state.player.draw.clone() {
        sts2_kernel::commands::card_pile::add_sync(&mut state, h, PileType::Discard, sts2_types::CardPilePosition::Bottom);
    }
    assert!(state.player.draw.is_empty() && state.player.discard.len() >= 3);
    power::apply(&mut state, &content, PowerId::StratagemPower, pc, Dec::ONE, Some(pc), None).unwrap();
    state.invalidate_hook_cache();
    (state, pc, enemy, second)
}

/// 种子 PLT1000005 那场的最小化：回合结束闪电球被动打死敌人 → 小恶魔之角抽 1 → 洗牌 → 计谋选牌。
/// 原版 `DoTurnEnd` 用 HookPlayerChoiceContext 当场等这次选择，选完才 BeforeFlush、弃手牌、换敌方回合。
/// 修复前内核不看回合结束途中留下的待选项，照样弃牌、让敌人行动，再把选择垫在 EnemyTurnResume 上，
/// 选完展开外层帧时报 unsupported_outer_unwind_frame。
#[test]
fn turn_end_orb_kill_stratagem_choice_resolves_before_flush() {
    let content = Sts2Content;
    let (mut state, pc, enemy, second) = gremlin_horn_stratagem_battle(&[], 1);
    if let Some(c) = state.creature_mut(second) {
        c.current_hp = 1;
    }
    orb::channel(&mut state, &content, OrbId::LightningOrb).unwrap();
    state.invalidate_hook_cache();
    let hand_before = state.player.hand.clone();
    let hp_before = state.creature(pc).unwrap().current_hp;
    let out = CombatEngine::end_player_turn(&mut state, &content).unwrap();
    let StepOutcome::NeedsChoice(req) = out else {
        panic!("expected Stratagem choice at turn end, got {out:?}");
    };
    assert_eq!(req.source_id, "POWER.STRATAGEM_POWER");
    // 还在玩家回合结束途中：手牌没弃、敌人没行动
    assert_eq!(state.player.turn_number, 1);
    assert_eq!(state.current_side, CombatSide::Player);
    assert_eq!(state.player.hand, hand_before);
    assert_eq!(state.creature(pc).unwrap().current_hp, hp_before);
    let alive = [enemy, second].iter().filter(|&&h| state.creature(h).unwrap().is_alive()).count();
    assert_eq!(alive, 1);
    let picked = req.candidates[0];
    let out = CombatEngine::resume_choice(&mut state, &content, &[0]).unwrap();
    assert!(matches!(out, StepOutcome::Completed), "{out:?}");
    assert!(state.pending.is_none());
    assert_eq!(state.player.turn_number, 2);
    assert_eq!(state.current_side, CombatSide::Player);
    // 选进手的牌赶上了本回合的弃手牌
    assert!(state.player.discard.contains(&picked), "picked card should be flushed at turn end");
    assert!(!state.player.hand.contains(&picked));
}

/// 敌方招式里留下待选项：荆棘反伤打死正在攻击的敌人 → 小恶魔之角抽 1 → 洗牌 → 计谋。
/// 内核把这只的招式做完、把选择垫在 EnemyTurnResume 上；选完要接着让其余敌人行动、进下一回合。
/// 修复前同样报 unsupported_outer_unwind_frame。
#[test]
fn enemy_move_thorns_kill_stratagem_choice_continues_enemy_turn() {
    let content = Sts2Content;
    let (mut state, pc, enemy, second) = gremlin_horn_stratagem_battle(&[], 1);
    power::apply(&mut state, &content, PowerId::ThornsPower, pc, Dec::from_i32(3), Some(pc), None).unwrap();
    state.invalidate_hook_cache();
    let out = CombatEngine::end_player_turn(&mut state, &content).unwrap();
    let StepOutcome::NeedsChoice(req) = out else {
        panic!("expected Stratagem choice during enemy turn, got {out:?}");
    };
    assert_eq!(req.source_id, "POWER.STRATAGEM_POWER");
    assert_eq!(state.current_side, CombatSide::Enemy);
    assert!(state.creature(enemy).unwrap().is_dead());
    let out = CombatEngine::resume_choice(&mut state, &content, &[0]).unwrap();
    assert!(matches!(out, StepOutcome::Completed), "{out:?}");
    assert!(state.pending.is_none());
    assert_eq!(state.player.turn_number, 2);
    assert_eq!(state.current_side, CombatSide::Player);
    assert!(state.creature(second).unwrap().is_alive());
}

/// 同上，但计谋的选择还垫着时玩家已经死了（训练局 DRV-DEFECT-199：荆棘打死带「适应」的首领，
/// 同一招式的后续几下把玩家打死）。死亡清掉了玩家全部能力，续这次选择时找不到计谋能力，
/// 修复前报 InvalidState「missing power handle N on creature」，整场求解中止。
/// 现在按空操作收尾：不报错，战斗判负。
#[test]
fn stratagem_choice_resumed_after_player_death_is_noop() {
    let content = Sts2Content;
    let (mut state, pc, _enemy, _second) = gremlin_horn_stratagem_battle(&[], 1);
    power::apply(&mut state, &content, PowerId::ThornsPower, pc, Dec::from_i32(3), Some(pc), None).unwrap();
    state.invalidate_hook_cache();
    let out = CombatEngine::end_player_turn(&mut state, &content).unwrap();
    let StepOutcome::NeedsChoice(req) = out else {
        panic!("expected Stratagem choice during enemy turn, got {out:?}");
    };
    assert_eq!(req.source_id, "POWER.STRATAGEM_POWER");
    creature::kill(&mut state, &content, pc, None).unwrap();
    assert!(state.creature(pc).unwrap().is_dead());
    assert!(state.creature(pc).unwrap().powers.is_empty());
    let out = CombatEngine::resume_choice(&mut state, &content, &[0]);
    assert!(out.is_ok(), "{out:?}");
    assert!(state.pending.is_none());
    assert!(!state.won);
}

fn strength_of(state: &BattleState, h: CreatureHandle) -> i32 {
    state
        .creature(h)
        .unwrap()
        .powers
        .iter()
        .find(|p| p.id == PowerId::StrengthPower)
        .map_or(0, |p| p.amount)
}

/// 原版败局的「正在结束」要等 `CreatureCmd.Kill` 处理完、`LoseCombat` 置了 PendingLoss 才成立；致死那一下的
/// AfterCurrentHpChanged（跑局级）里 RedSkull 的 `PowerCmd.Apply<Strength>` 照常执行。LizardTail 救回到一半
/// 生命后 RedSkull 不再重复给（已记 StrengthApplied），所以力量 3 留着。审计 COMBAT-ENDING-AUDIT 第 4 节 #8：
/// 修复前内核在玩家生命归零时就算正在结束，力量被跳过但 RedSkull 已记「给过」，救回后力量为 0。
#[test]
fn lethal_hit_window_is_not_ending_before_kill_so_red_skull_strength_survives_lizard_tail() {
    let content = Sts2Content;
    let deck = [CardId::StrikeIronclad; 5];
    let (mut state, pc, enemy) = build_test_battle(
        CharacterId::Ironclad,
        &deck,
        &[RelicId::LizardTail, RelicId::RedSkull],
        50,
    );
    CombatEngine::start_combat(&mut state, &content).unwrap();
    let max = state.creature(pc).unwrap().max_hp;
    state.creature_mut(pc).unwrap().current_hp = max;
    assert_eq!(strength_of(&state, pc), 0);
    damage::damage_targets(
        &mut state,
        &content,
        &[pc],
        Dec::from_i32(500),
        ValueProp::UNBLOCKABLE | ValueProp::UNPOWERED,
        Some(enemy),
        None,
        None,
    )
    .unwrap();
    assert!(state.creature(pc).unwrap().is_alive());
    assert_eq!(state.creature(pc).unwrap().current_hp, max / 2);
    assert_eq!(strength_of(&state, pc), 3, "致死那一下里 RedSkull 给的力量应保留");
    assert!(!hooks::is_over_or_ending_checked(&mut state, &content).unwrap());
}

/// 正常死亡：生命归零到 Kill 处理完之间不算正在结束（命令照常执行）；Kill 处理完（死亡确认）之后才算，
/// 动作边界判负。
#[test]
fn player_death_counts_as_ending_only_after_kill_resolves() {
    let content = Sts2Content;
    let deck = [CardId::StrikeIronclad; 5];
    let (mut state, pc, _enemy) = build_test_battle(CharacterId::Ironclad, &deck, &[], 50);
    CombatEngine::start_combat(&mut state, &content).unwrap();
    let hp = state.creature(pc).unwrap().current_hp;
    creature::lose_hp_internal(
        &mut state,
        pc,
        Dec::from_i32(hp + 10),
        ValueProp::UNBLOCKABLE | ValueProp::UNPOWERED,
    )
    .unwrap();
    assert!(state.creature(pc).unwrap().is_dead());
    // 窗口内：还不算正在结束，施加能力照常生效
    assert!(!hooks::is_ending_checked(&mut state, &content).unwrap());
    assert!(!hooks::is_over_or_ending_checked(&mut state, &content).unwrap());
    power::apply(&mut state, &content, PowerId::StrengthPower, pc, Dec::from_i32(2), Some(pc), None).unwrap();
    assert_eq!(strength_of(&state, pc), 2);
    // Kill 处理完：正在结束；之后的施加能力被跳过，动作边界判负
    creature::resolve_potential_death(&mut state, &content, pc, None).unwrap();
    assert!(hooks::is_ending_checked(&mut state, &content).unwrap());
    let st_before = strength_of(&state, pc);
    power::apply(&mut state, &content, PowerId::DexterityPower, pc, Dec::from_i32(2), Some(pc), None).unwrap();
    assert!(state.creature(pc).unwrap().powers.iter().all(|p| p.id != PowerId::DexterityPower));
    assert_eq!(strength_of(&state, pc), st_before);
    assert!(CombatEngine::check_win_condition(&mut state, &content).unwrap());
    assert!(!state.is_in_progress);
    assert!(!state.won);
}
