//! 终局摘要与进战完整性的定向测试：每个新字段一个最小场景，断言单步出口导出的值。
//! 场景都从「开战后第 1 回合」的内核导出状态出发，再按需要改 JSON（模拟抓取器给的状态）。

use serde_json::{Value, json};
use std::sync::Arc;
use sts2_combat_rs::step_oracle_json;
use sts2_content::Sts2Content;
use sts2_kernel::snapshot::export_live_state;
use sts2_kernel::{
    BattleState, CardHandle, CardInst, CardTempFlags, CombatEngine, ContentDispatcher, CreatureHandle,
    CreatureInst, MonsterInst, PlayerCounters, PlayerInst, RelicInst, RootStaticContext, SemanticHistory,
};
use sts2_types::{
    CardId, CardKeywords, CharacterId, CombatSide, GameMode, MonsterId, PileType, PlayerRngSet, PlayerTurnPhase,
    RelicId, Rng, RoomType, RunRngSet,
};

fn card(content: &Sts2Content, h: u32, cid: CardId) -> CardInst {
    let meta = content.card_meta(cid).unwrap();
    CardInst {
        handle: CardHandle(h),
        id: cid,
        upgrade_level: 0,
        canonical_base_energy_cost: meta.canonical_energy_cost as i16,
        base_energy_cost: meta.canonical_energy_cost as i16,
        captured_energy_x_value: 0,
        base_replay_count: 0,
        floor_added_to_deck: sts2_kernel::OptI16::some(1),
        deck_card_handle: sts2_kernel::OptCardHandle::some(CardHandle(h)),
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
    }
}

/// 一名铁甲战士（燃烧之血 + 给定遗物）对一个给定怪物，开战后导出成 JSON。牌组全是打击（保证第 1 回合手里有攻击）。
fn opening(monster: MonsterId, enemy_hp: i32, relics: &[RelicId]) -> Value {
    let content = Sts2Content;
    let run_rngs = RunRngSet::from_string_seed("TERMINAL_SUMMARY_1");
    let player_rngs = PlayerRngSet::from_seed(run_rngs.seed);
    let pc = CreatureHandle(1);
    let ec = CreatureHandle(2);
    let cards: Vec<CardInst> = (1..=5).map(|h| card(&content, h, CardId::StrikeIronclad)).collect();
    let deck = cards.iter().map(|c| c.handle).collect();
    let mut rel = vec![RelicInst {
        id: RelicId::BurningBlood,
        is_wax: false,
        is_melted: false,
        stack_count: 1,
        floor_added_to_deck: None,
        private_fields: Default::default(),
    }];
    for &r in relics {
        rel.push(RelicInst { id: r, is_wax: false, is_melted: false, stack_count: 1, floor_added_to_deck: None, private_fields: Default::default() });
    }
    let mut state = BattleState {
        static_ctx: Arc::new(RootStaticContext {
            encounter_id: "TEST_ENCOUNTER".to_owned(),
            encounter_is_weak: false,
            room_type: RoomType::Monster,
            encounter_slots: vec!["slot_0".to_owned()],
            game_mode: GameMode::Standard,
            ascension: 0,
            character_id: CharacterId::Ironclad,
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
        next_creature_id: 2,
        initial_encounter_monster_count: 1,
        next_card_handle: 6,
        next_creature_handle: 3,
        next_power_handle: 1,
        next_attack_id: 1,
        run_rngs,
        player_rngs,
        player: PlayerInst {
            creature_handle: pc,
            current_hp: 70,
            max_hp: 80,
            block: 0,
            cumulative_hp_lost: 0,
            gold: 99,
            max_energy: 3,
            base_orb_slot_count: 0,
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
            deck,
            potion_slots: smallvec::smallvec![None, None, None],
            combat_generated_potion_mask: 0,
            orb_capacity: 0,
            orbs: Vec::new(),
            arrows: Vec::new(),
            relics: rel,
            card_or_potion_effect_depth: 0,
        },
        cards,
        card_extensions: Vec::new(),
        creatures: vec![
            CreatureInst {
                handle: pc,
                combat_id: Some(0),
                side: CombatSide::Player,
                slot_name: None,
                is_player: true,
                pet_owner_player_index: None,
                monster_id: None,
                current_hp: 70,
                max_hp: 80,
                block: 0,
                cumulative_hp_lost: 0,
                is_detached: false,
                monster: None,
                has_minion_power: false,
                powers: Vec::new(),
            },
            CreatureInst {
                handle: ec,
                combat_id: Some(1),
                side: CombatSide::Enemy,
                slot_name: Some(std::borrow::Cow::Borrowed("slot_0")),
                is_player: false,
                pet_owner_player_index: None,
                monster_id: Some(monster),
                current_hp: enemy_hp,
                max_hp: enemy_hp.max(1),
                block: 0,
                cumulative_hp_lost: 0,
                is_detached: false,
                monster: Some(Box::new(MonsterInst {
                    monster_id: monster,
                    rng: Rng::from_seed(77),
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
            },
        ],
        power_extensions: Vec::new(),
        ally_handles: vec![pc],
        enemy_handles: vec![ec],
        escaped_handles: smallvec::SmallVec::new(),
        removed_handles: smallvec::SmallVec::new(),
        spawned_enemy_handles: smallvec::smallvec![ec],
        pet_handles: smallvec::SmallVec::new(),
        attacking_creatures: smallvec::SmallVec::new(),
        deferred_death_cleanup: smallvec::SmallVec::new(),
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
    CombatEngine::start_combat(&mut state, &content).unwrap();
    serde_json::to_value(export_live_state(&state).unwrap()).unwrap()
}

fn step(state: &Value, actions: Value) -> Value {
    let req = json!({"state": state, "actions": actions});
    serde_json::to_value(step_oracle_json(&serde_json::to_vec(&req).unwrap())).unwrap()
}

fn enemy_handle(st: &Value) -> i64 {
    st["enemyHandles"][0].as_i64().unwrap()
}

/// 手里第一张牌打敌人。
fn strike(st: &Value) -> Value {
    json!([{"kind": "PlayCard", "cardHandle": st["player"]["handHandles"][0], "targetHandle": enemy_handle(st)}])
}

fn int_field(v: i32) -> Value {
    json!({"kind": "Int", "intValue": v})
}

fn summary(resp: &Value) -> &Value {
    assert_eq!(resp["outcome"], "CombatEnded", "{}", resp["error"]);
    &resp["terminalSummary"]
}

#[test]
fn basic_victory_hp_gold_rng_and_post_combat() {
    let st = opening(MonsterId::FuzzyWurmCrawler, 1, &[]);
    let resp = step(&st, strike(&st));
    let s = summary(&resp);
    assert_eq!(s["schema"], 1);
    assert_eq!(s["won"], true);
    assert_eq!(s["ended"], true);
    assert_eq!(s["hp"], json!({"start": 70, "end": 70, "delta": 0}));
    assert_eq!(s["maxHp"], json!({"start": 80, "end": 80, "delta": 0}));
    assert_eq!(s["gold"]["start"], 99);
    assert_eq!(s["gold"]["delta"], 0);
    assert_eq!(s["gold"]["recoverableOnVictory"], 0);
    // 12 + 4 条流，消耗 = 终局 − 开战，开战值取导入时的计数。
    assert_eq!(s["rng"]["run"].as_array().unwrap().len(), 12);
    assert_eq!(s["rng"]["player"].as_array().unwrap().len(), 4);
    for c in s["rng"]["run"].as_array().unwrap() {
        assert_eq!(c["consumed"].as_i64().unwrap(), c["end"].as_i64().unwrap() - c["start"].as_i64().unwrap());
    }
    assert_eq!(s["rng"]["run"][1]["stream"], "Shuffle");
    assert_eq!(s["rng"]["player"][3]["stream"], "NonCombatGeneration");
    // 燃烧之血在原版战后段回血：列出、条件满足。
    let pend = s["postCombatPending"].as_array().unwrap();
    assert!(pend.iter().any(|e| e["id"] == "RELIC.BURNING_BLOOD" && e["conditionMet"] == true && e["affects"] == json!(["hp"])));
    assert!(s["deck"]["changes"].as_array().unwrap().is_empty());
    assert_eq!(s["deck"]["endCount"], 5);
}

#[test]
fn defeat_has_no_post_combat_entries() {
    let mut st = opening(MonsterId::FuzzyWurmCrawler, 60, &[]);
    st["player"]["currentHp"] = json!(1);
    for c in st["creatures"].as_array_mut().unwrap() {
        if c["isPlayer"] == true {
            c["currentHp"] = json!(1);
        }
    }
    let resp = step(&st, json!([{"kind": "EndTurn"}, {"kind": "EndTurn"}, {"kind": "EndTurn"}]));
    let s = summary(&resp);
    assert_eq!(s["won"], false);
    assert!(s["postCombatPending"].as_array().unwrap().is_empty());
}

#[test]
fn gold_recoverable_when_heist_holder_dies() {
    let mut st = opening(MonsterId::FatGremlin, 1, &[]);
    // 模拟偷走 15 金币之后：肥地精带着 HeistPower(15)。
    let eh = enemy_handle(&st);
    for c in st["creatures"].as_array_mut().unwrap() {
        if c["handle"].as_i64() == Some(eh) {
            c["powers"] = json!([{"powerId": "POWER.HEIST_POWER", "amount": 15, "amountOnTurnStart": 15,
                "skipNextDurationTick": false, "applierCreatureHandle": eh,
                "privateFields": {"HeistPower.<Target>k__BackingField": {"kind": "CreatureHandle", "intValue": 1}}}]);
        }
    }
    st["player"]["gold"] = json!(84);
    st["goldWasStolen"] = json!(false);
    let resp = step(&st, strike(&st));
    let s = summary(&resp);
    assert_eq!(s["gold"]["recoverableOnVictory"], 15);
    assert_eq!(s["gold"]["delta"], 0);
    assert!(s["postCombatPending"].as_array().unwrap().iter().any(|e| e["id"] == "POWER.HEIST_POWER"));
    // 记账字段跟着状态导出（下次从这个状态导入时不丢）。
    assert_eq!(resp["state"]["goldRecoverableOnVictory"], 15);
}

#[test]
fn generated_potion_flag_survives_import_and_export() {
    let mut st = opening(MonsterId::FuzzyWurmCrawler, 1, &[]);
    st["player"]["potionSlots"] = json!(["POTION.BLOCK_POTION", "POTION.FIRE_POTION", null]);
    st["combatGeneratedPotionMask"] = json!(2);
    let resp = step(&st, strike(&st));
    let s = summary(&resp);
    let slots = s["potionSlots"].as_array().unwrap();
    assert_eq!(slots[0]["status"], "original");
    assert_eq!(slots[0]["generatedInCombat"], false);
    assert_eq!(slots[1]["status"], "generated");
    assert_eq!(slots[1]["generatedInCombat"], true);
    assert_eq!(slots[1]["end"], "POTION.FIRE_POTION");
    assert_eq!(slots[2]["status"], "empty");
    assert_eq!(resp["state"]["combatGeneratedPotionMask"], 2);
}

#[test]
fn per_card_growth_is_a_permanent_deck_change() {
    let mut st = opening(MonsterId::FuzzyWurmCrawler, 1, &[]);
    // 加一张遗传算法：牌组版本柄 50、手里的战斗副本柄 51（deckCardHandle = 50），私有字段照抓取器的写法。
    let cards = st["cards"].as_array_mut().unwrap();
    let mut deck_ga = cards[0].clone();
    deck_ga["handle"] = json!(50);
    deck_ga["cardId"] = json!("CARD.GENETIC_ALGORITHM");
    deck_ga["deckCardHandle"] = json!(50);
    deck_ga["canonicalBaseEnergyCost"] = json!(1);
    deck_ga["baseEnergyCost"] = json!(1);
    deck_ga["privateFields"] = json!({
        "GeneticAlgorithm._currentBlock": int_field(4), "GeneticAlgorithm._increasedBlock": int_field(3),
        "GeneticAlgorithm._increase": int_field(3)});
    let mut combat_ga = deck_ga.clone();
    combat_ga["handle"] = json!(51);
    cards.push(deck_ga);
    cards.push(combat_ga);
    st["player"]["deckHandles"].as_array_mut().unwrap().push(json!(50));
    st["player"]["handHandles"].as_array_mut().unwrap().insert(0, json!(51));
    st["nextCardHandle"] = json!(52);
    let eh = enemy_handle(&st);
    let strike_h = st["player"]["handHandles"][1].clone();
    let resp = step(&st, json!([{"kind": "PlayCard", "cardHandle": 51},
        {"kind": "PlayCard", "cardHandle": strike_h, "targetHandle": eh}]));
    let s = summary(&resp);
    assert_eq!(s["growth"]["geneticAlgorithm"], 1);
    let ch = s["deck"]["changes"].as_array().unwrap();
    let ga = ch.iter().find(|c| c["handle"] == 50 && c["kind"] == "fieldsChanged").expect("GA 成长应作为牌组变化导出");
    let inc = ga["fieldChanges"].as_array().unwrap().iter().find(|f| f["key"] == "GeneticAlgorithm._increasedBlock").unwrap();
    assert_eq!(inc["intDelta"], 3);
    assert_eq!(inc["end"]["intValue"], 6);
    assert!(s["deck"]["end"].as_array().unwrap().iter().any(|c| c["handle"] == 50
        && c["privateFields"]["GeneticAlgorithm._currentBlock"]["intValue"] == 7));
    // 成长计数跟着状态导出。
    assert_eq!(resp["state"]["growthRewards"]["geneticAlgorithm"], 1);
}

#[test]
fn swipe_card_returned_on_thief_death() {
    let mut st = opening(MonsterId::ThievingHopper, 1, &[]);
    // 模拟盗贼已偷走牌组牌 5：牌组里没有它、它不在任何牌堆，盗贼带着 SwipePower(StolenCard = 5)。
    let eh = enemy_handle(&st);
    for c in st["creatures"].as_array_mut().unwrap() {
        if c["handle"].as_i64() == Some(eh) {
            c["powers"] = json!([{"powerId": "POWER.SWIPE_POWER", "amount": 1, "amountOnTurnStart": 1,
                "skipNextDurationTick": false, "applierCreatureHandle": eh,
                "privateFields": {"SwipePower.<StolenCard>k__BackingField": {"kind": "CardHandle", "intValue": 5}}}]);
        }
    }
    // 偷发生在导入之前：牌组里已经没有牌 5（导入后它不在任何牌堆）。
    let root_deck: Vec<Value> = st["player"]["deckHandles"].as_array().unwrap().clone();
    assert!(root_deck.contains(&json!(5)));
    let mut stolen = st.clone();
    stolen["player"]["deckHandles"] = json!(root_deck.iter().filter(|h| **h != json!(5)).cloned().collect::<Vec<_>>());
    let resp = step(&stolen, strike(&stolen));
    let s = summary(&resp);
    let ret = s["deck"]["returnedByThiefDeath"].as_array().unwrap();
    assert_eq!(ret.len(), 1);
    assert_eq!(ret[0]["handle"], 5);
    assert_eq!(ret[0]["cardId"], "CARD.STRIKE_IRONCLAD");
    assert_eq!(resp["state"]["thiefReturnedDeckCards"], json!([5]));
    // 原版 RunState.AddCard 不放进牌组，战斗结束那一刻真游戏牌组里没有这张牌（领取 SpecialCardReward 才加入）：
    // 终局牌组 `end` 不含它，与真游戏 Hook.AfterCombatEnd 时的牌组逐张对应。
    let end = s["deck"]["end"].as_array().unwrap();
    assert!(end.iter().all(|c| c["handle"] != 5));
    assert_eq!(end.len(), root_deck.len() - 1);
    let pend = s["postCombatPending"].as_array().unwrap().iter().find(|e| e["id"] == "POWER.SWIPE_POWER").unwrap().clone();
    assert!(pend["basis"].as_str().unwrap().contains("领取时才进牌组"), "{pend}");
}

#[test]
fn swipe_removal_reason_from_root_deck() {
    // 根牌组里有牌 5，战斗里被偷（这里直接让终局牌组缺它、盗贼还活着），removed 的原因是 stolenBySwipe。
    let st = opening(MonsterId::FuzzyWurmCrawler, 1, &[]);
    let content = Sts2Content;
    let root = sts2_kernel::import_live_state(&serde_json::from_value(st.clone()).unwrap(), &content).unwrap();
    let mut end = root.clone();
    end.player.deck.retain(|h| *h != CardHandle(5));
    if let Some(c) = end.card_mut(CardHandle(5)) {
        c.pile = PileType::None;
    }
    end.semantic_history.thief_returned_deck_cards.push(CardHandle(5));
    let s = serde_json::to_value(sts2_kernel::build_terminal_summary(&root, &end, true)).unwrap();
    let rm = s["deck"]["changes"].as_array().unwrap().iter().find(|c| c["kind"] == "removed").unwrap().clone();
    assert_eq!(rm["handle"], 5);
    assert_eq!(rm["reason"], "stolenBySwipe");
}

#[test]
fn relic_persistent_counter_terminal_value() {
    let mut st = opening(MonsterId::FuzzyWurmCrawler, 1, &[RelicId::PenNib]);
    for r in st["relics"].as_array_mut().unwrap() {
        if r["relicId"] == "RELIC.PEN_NIB" {
            r["privateFields"] = json!({"PenNib._attacksPlayed": int_field(3)});
        }
    }
    let resp = step(&st, strike(&st));
    let s = summary(&resp);
    let nib = s["relics"].as_array().unwrap().iter().find(|r| r["relicId"] == "RELIC.PEN_NIB").unwrap();
    let f = &nib["persistentFields"][0];
    assert_eq!(f["property"], "AttacksPlayed");
    assert_eq!(f["kernelKey"], "PenNib._attacksPlayed");
    assert_eq!(f["start"]["intValue"], 3);
    assert_eq!(f["end"]["intValue"], 4);
    assert_eq!(f["changed"], true);
    assert_eq!(nib["presentAtStart"], true);
}

#[test]
fn pen_nib_counter_is_stored_mod_10_like_vanilla() {
    // 原版 `PenNib.AttacksPlayed` 的 setter 存 `value % 10`：第 10 次攻击（计数 9 → 加倍）之后存 0，不是 10。
    let mut st = opening(MonsterId::FuzzyWurmCrawler, 1, &[RelicId::PenNib]);
    for r in st["relics"].as_array_mut().unwrap() {
        if r["relicId"] == "RELIC.PEN_NIB" {
            r["privateFields"] = json!({"PenNib._attacksPlayed": int_field(9)});
        }
    }
    let resp = step(&st, strike(&st));
    let s = summary(&resp);
    let nib = s["relics"].as_array().unwrap().iter().find(|r| r["relicId"] == "RELIC.PEN_NIB").unwrap();
    let f = &nib["persistentFields"][0];
    assert_eq!(f["start"]["intValue"], 9);
    assert_eq!(f["end"]["intValue"], 0, "{nib}");
    // 导出的状态里同样是取模后的值。
    let relic = resp["state"]["relics"].as_array().unwrap().iter().find(|r| r["relicId"] == "RELIC.PEN_NIB").unwrap();
    assert_eq!(relic["privateFields"]["PenNib._attacksPlayed"]["intValue"], 0, "{relic}");
}

#[test]
fn unknown_ids_fail_the_whole_request_with_unknown_id() {
    let st = opening(MonsterId::FuzzyWurmCrawler, 1, &[]);
    for (path, bad, kind) in [
        ("card", "CARD.NOT_A_REAL_CARD", "Card"),
        ("relic", "RELIC.NOT_A_REAL_RELIC", "Relic"),
        ("potion", "POTION.NOT_A_REAL_POTION", "Potion"),
        ("power", "POWER.NOT_A_REAL_POWER", "Power"),
        ("monster", "MONSTER.NOT_A_REAL_MONSTER", "Monster"),
        ("rng", "NotARealStream", "RunRngStream"),
    ] {
        let mut s = st.clone();
        match path {
            "card" => s["cards"][0]["cardId"] = json!(bad),
            "relic" => s["relics"][0]["relicId"] = json!(bad),
            "potion" => s["player"]["potionSlots"][0] = json!(bad),
            "power" => {
                s["creatures"][1]["powers"] = json!([{"powerId": bad, "amount": 1, "amountOnTurnStart": 1,
                    "skipNextDurationTick": false, "applierCreatureHandle": null}])
            }
            "monster" => s["creatures"][1]["monsterId"] = json!(bad),
            _ => s["runRngs"][bad] = s["runRngs"]["Shuffle"].clone(),
        }
        let resp = step(&s, json!([]));
        assert_eq!(resp["outcome"], "Unsupported", "{path}");
        assert_eq!(resp["errorCode"], "UnknownId", "{path}");
        assert_eq!(resp["unknownId"], json!({"kind": kind, "id": bad}), "{path}");
        assert!(resp["state"].is_null());
    }
}

#[test]
fn pool_mismatch_is_reported() {
    let mut st = opening(MonsterId::FuzzyWurmCrawler, 1, &[]);
    // 角色池里混进一张静默的牌，且把两张铁甲牌的次序倒过来。
    let pool = sts2_types::character_card_pool(CharacterId::Ironclad);
    let mut ids: Vec<String> = pool.iter().take(6).map(|c| c.model_id_str().to_owned()).collect();
    ids.swap(1, 2);
    ids.push(CardId::Neutralize.model_id_str().to_owned());
    st["unlockedCharacterCards"] = json!(ids);
    let resp = step(&st, json!([]));
    assert_eq!(resp["outcome"], "Ok");
    let w = resp["importWarnings"].as_array().unwrap();
    assert!(w.iter().any(|x| x["kind"] == "poolExtra" && x["pool"] == "characterCards"
        && x["ids"] == json!(["CARD.NEUTRALIZE"])), "{w:?}");
    assert!(w.iter().any(|x| x["kind"] == "poolOrder" && x["pool"] == "characterCards"), "{w:?}");
    assert!(w.iter().any(|x| x["kind"] == "poolMissing" && x["pool"] == "characterCards"), "{w:?}");
    // 没带池时不报。
    let clean = opening(MonsterId::FuzzyWurmCrawler, 1, &[]);
    assert!(step(&clean, json!([])).get("importWarnings").is_none());
}

#[test]
fn allow_rng_potions_new_name_and_old_alias() {
    let base = r#"{"beamWidth":8,"maxNodes":100,"timeBudgetMs":0,"allowPotions":true,"#;
    let old: sts2_search::SearchPolicy = serde_json::from_str(&format!("{base}\"allowRandomCards\":true}}")).unwrap();
    let new: sts2_search::SearchPolicy = serde_json::from_str(&format!("{base}\"allowRngPotions\":true}}")).unwrap();
    assert!(old.allow_rng_potions() && new.allow_rng_potions());
    // 序列化仍写旧名（常驻句柄与策略文件按序列化后的键校验覆盖表）。
    let v = serde_json::to_value(&new).unwrap();
    assert_eq!(v["allowRandomCards"], true);
    assert!(v.get("allowRngPotions").is_none());
}

mod common;

/// 常驻句柄的 `returnFinalState` 复用单步导出：终局摘要随之给出（不改 resident.rs，只验证接得上）。
#[test]
fn resident_final_state_carries_terminal_summary() {
    let h = common::create(None);
    let mut req = common::small_request(common::SMALL_NORMAL_ROOTS[0], 24, 5000);
    req["returnFinalState"] = json!(true);
    let r = common::solve(h, &req);
    let fs = &r["finalState"];
    if fs["outcome"] == "CombatEnded" {
        let s = &fs["terminalSummary"];
        assert_eq!(s["schema"], 1);
        assert_eq!(s["won"], fs["won"]);
        assert_eq!(s["hp"]["end"], fs["state"]["player"]["currentHp"]);
        assert_eq!(s["hp"]["start"], req["liveState"]["player"]["currentHp"]);
    }
    sts2_combat_rs::resident::sts2_rs_resident_destroy(h);
}
