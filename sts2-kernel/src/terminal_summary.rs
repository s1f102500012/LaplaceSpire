//! 终局摘要（`CombatTerminalSummary`）：战斗判出胜负那一刻的跨战状态，只用来校验「把路线放回真游戏回放」
//! 的结果是否与内核一致，不用来写回游戏状态（约定见 `docs/LAPLACE-INTERFACE-DECISIONS-2026-12-01.md` 第 2 节，
//! 字段表与口径见 `docs/TERMINAL-SUMMARY-2026-12-01.md`）。
//!
//! - 取值时刻：内核返回 `StepOutcome::CombatEnded` 时的状态，对应原版 `CombatManager.EndCombatInternal`
//!   里 `Hook.AfterCombatEnd` 之前（之前只有 `ReviveBeforeCombatEnd`，单人胜利时无作用）。战后段一律不执行。
//! - 「开战」口径：导入那一刻的状态（`import_live_state` 把它记成 `TerminalBaseline`，挂在
//!   `RootStaticContext.terminal_baseline` 上；从开战第 1 回合进战时就是开战状态，从战斗中途导入时是导入那一刻）。
//!   所有 `delta` / `changes` 都相对这份基线。基线随静态上下文（`Arc`）走，不进打包、不进哈希。
//! - 纯函数：只读两个状态，不改任何东西，可以在单步出口、常驻句柄（`returnFinalState`）里直接调用。

use crate::snapshot::{FieldValueDto, export_field_value};
use crate::state::{
    BattleState, CardExtension, CardHandle, CardInst, EnchantmentInst, FieldMap, FieldValue, GrowthCounters, PlayerInst,
    RelicInst,
};
use serde::{Deserialize, Serialize};
use std::collections::BTreeMap;
use sts2_types::{
    CardId, PlayerRngSet, PlayerRngType, PotionId, PowerId, RelicId, RoomType, RunRngSet, RunRngType,
};

/// 牌组牌在开战时的样子（终局摘要比较用）。
#[derive(Clone, Debug, PartialEq, Eq)]
pub struct BaselineCard {
    pub handle: CardHandle,
    pub id: CardId,
    pub upgrade_level: i32,
    pub enchantment: Option<EnchantmentInst>,
    pub private_fields: FieldMap,
}

/// 终局摘要的「开战」基线：导入那一刻的生命、最大生命、金币、药水栏、牌组、遗物与随机数流计数。
#[derive(Clone, Debug, PartialEq, Eq)]
pub struct TerminalBaseline {
    pub hp: i32,
    pub max_hp: i32,
    pub gold: i32,
    pub potion_slots: Vec<Option<PotionId>>,
    pub deck: Vec<BaselineCard>,
    pub relics: Vec<RelicInst>,
    pub run_rng_counters: [i32; 12],
    pub player_rng_counters: [i32; 4],
}

impl TerminalBaseline {
    /// 由导入时的各部分构造（`import_live_state` 在建好状态之前调用）。
    pub fn from_parts(
        player: &PlayerInst,
        cards: &[CardInst],
        card_extensions: &[CardExtension],
        run_rngs: &RunRngSet,
        player_rngs: &PlayerRngSet,
    ) -> Self {
        let ext = |c: &CardInst| c.ext_index.and_then(|i| card_extensions.get(i as usize));
        let deck = player
            .deck
            .iter()
            .filter_map(|&h| cards.iter().find(|c| c.handle == h))
            .map(|c| BaselineCard {
                handle: c.handle,
                id: c.id,
                upgrade_level: c.upgrade_level,
                enchantment: ext(c).and_then(|e| e.enchantment.clone()),
                private_fields: ext(c).map(|e| e.private_fields.clone()).unwrap_or_default(),
            })
            .collect();
        Self {
            hp: player.current_hp,
            max_hp: player.max_hp,
            gold: player.gold,
            potion_slots: player.potion_slots.to_vec(),
            deck,
            relics: player.relics.clone(),
            run_rng_counters: run_rngs.streams.map(|r| r.counter),
            player_rng_counters: player_rngs.streams.map(|r| r.counter),
        }
    }

    pub fn from_state(state: &BattleState) -> Self {
        Self::from_parts(&state.player, &state.cards, &state.card_extensions, &state.run_rngs, &state.player_rngs)
    }

    fn card(&self, h: CardHandle) -> Option<&BaselineCard> {
        self.deck.iter().find(|c| c.handle == h)
    }
}

/// 摘要格式版本；字段只增不改，改了口径才升。
pub const TERMINAL_SUMMARY_SCHEMA: u32 = 1;

#[derive(Clone, Debug, Serialize, Deserialize, PartialEq, Eq)]
#[serde(rename_all = "camelCase")]
pub struct ValueDelta {
    pub start: i32,
    pub end: i32,
    pub delta: i32,
}

impl ValueDelta {
    fn new(start: i32, end: i32) -> Self {
        Self { start, end, delta: end.saturating_sub(start) }
    }
}

#[derive(Clone, Debug, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct GoldSummary {
    pub start: i32,
    pub end: i32,
    pub delta: i32,
    /// 被偷的金币里「胜利后原版会还回来」的数额：持有 HeistPower 的敌人（肥地精）死亡时累加。
    /// 原版以额外奖励（`GoldReward(wasGoldStolenBack)`）在奖励界面发放；内核不发，只记账。败局时也照记，但原版不会发。
    pub recoverable_on_victory: i32,
    /// 战斗中是否发生过「偷金币后被打死」的事件（原版 `GremlinMercNormal.MarkGoldStolen`，影响战后金币掉落比例）。
    pub gold_was_stolen: bool,
}

#[derive(Clone, Debug, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct PotionSlotSummary {
    pub slot: usize,
    /// 开战（导入时）这一栏的药水 ID。
    pub start: Option<String>,
    /// 终局这一栏的药水 ID。
    pub end: Option<String>,
    /// `"empty"` | `"original"`（开战就有、没被换过的那一瓶）| `"generated"`（这场战斗里生成的）。
    pub status: String,
    pub generated_in_combat: bool,
}

#[derive(Clone, Debug, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct DeckCardBrief {
    pub handle: i32,
    pub card_id: String,
    pub upgrade_level: i32,
    pub enchantment_id: Option<String>,
    pub enchantment_amount: Option<i32>,
    /// 牌组牌的私有字段（遗传算法、镰刀、炫技等按实例累积的成长都在这里）。
    #[serde(default, skip_serializing_if = "BTreeMap::is_empty")]
    pub private_fields: BTreeMap<String, FieldValueDto>,
}

#[derive(Clone, Debug, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct FieldChange {
    pub key: String,
    pub start: Option<FieldValueDto>,
    pub end: Option<FieldValueDto>,
    /// 两边都是整数时的差（成长计数、累积数值）。
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub int_delta: Option<i32>,
}

#[derive(Clone, Debug, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct DeckCardChange {
    /// `"removed"` | `"added"` | `"transformed"` | `"upgraded"` | `"enchantmentChanged"` | `"fieldsChanged"`。
    /// 同一张牌同时有多种变化时逐条列出（例如先成长又升级）。
    pub kind: String,
    pub handle: i32,
    pub start: Option<DeckCardBrief>,
    pub end: Option<DeckCardBrief>,
    #[serde(default, skip_serializing_if = "Vec::is_empty")]
    pub field_changes: Vec<FieldChange>,
    /// `removed` 的原因：`"stolenBySwipe"`（被盗贼偷走，见 `returnedByThiefDeath`）或 `"other"`。
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub reason: Option<String>,
}

#[derive(Clone, Debug, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct DeckSummary {
    pub start_count: usize,
    pub end_count: usize,
    /// 终局牌组（内核口径，不含「小偷死亡还回」的牌）。
    pub end: Vec<DeckCardBrief>,
    pub changes: Vec<DeckCardChange>,
    /// 持有 `SwipePower` 的盗贼死亡时原版要还回的牌（按发生次序）。**战斗结束那一刻不在牌组里**：
    /// 原版 `SwipePower.BeforeDeath` 调的 `RunState.AddCard` 只把牌登记回跑局（不进牌组），
    /// 同时加一份 `SpecialCardReward`，玩家在奖励界面领取时才经 `CardPileCmd.Add(…, Deck)` 加入牌组
    /// （那时会触发「牌进牌组」的遗物连锁）。所以与真游戏战斗结束时的牌组比较只用 `end`；
    /// 这些牌与房间额外奖励里的 `SpecialCardReward` 对照。
    pub returned_by_thief_death: Vec<DeckCardBrief>,
}

#[derive(Clone, Debug, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct RelicPersistentField {
    /// 原版 `[SavedProperty]` 属性名（跨战、存进存档的量）。
    pub property: String,
    /// 内核私有字段键（与上游抓取器写的键一致）。
    pub kernel_key: String,
    /// 终局值；内核状态里没有这个键时为 null（未追踪：抓取器不写或内核不读）。
    pub end: Option<FieldValueDto>,
    pub start: Option<FieldValueDto>,
    pub changed: bool,
}

#[derive(Clone, Debug, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct RelicSummary {
    pub index: usize,
    pub relic_id: String,
    pub stack_count: i32,
    pub is_wax: bool,
    pub is_melted: bool,
    /// 这件遗物在开战时是否就有（按 ID 与同 ID 名次对应）。
    pub present_at_start: bool,
    /// 原版跨战计数（`[SavedProperty]`）逐项的终局值。
    #[serde(default, skip_serializing_if = "Vec::is_empty")]
    pub persistent_fields: Vec<RelicPersistentField>,
    /// 全部私有字段里相对开战变了的键（含只在战斗内有效、战后段会重置的计数）。
    #[serde(default, skip_serializing_if = "Vec::is_empty")]
    pub changed_private_fields: Vec<FieldChange>,
}

#[derive(Clone, Debug, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct RngCounter {
    pub stream: String,
    pub start: i32,
    pub end: i32,
    pub consumed: i32,
}

#[derive(Clone, Debug, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct RngSummary {
    /// 12 条跑局级随机数流（`RunState.Rng`），按 `RunRngType` 次序。
    pub run: Vec<RngCounter>,
    /// 4 条玩家级随机数流（`Player.PlayerRng`），按 `PlayerRngType` 次序。
    pub player: Vec<RngCounter>,
}

#[derive(Clone, Debug, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct PostCombatEntry {
    /// `"Relic"` | `"Power"` | `"Card"` | `"Encounter"`。
    pub source_kind: String,
    pub id: String,
    /// 原版钩子：`AfterCombatEnd` / `AfterCombatVictoryEarly` / `AfterCombatVictory` / `CombatRoom.OnCombatEnded` /
    /// `BeforeDeath(额外奖励)`。
    pub hook: String,
    /// 会改变的跨战状态：`hp` / `maxHp` / `gold` / `deck` / `relicCounter` / `relicSet` / `reward`。
    pub affects: Vec<String>,
    /// 战后段会消耗的随机数流（回放比较流计数时要在 `Hook.AfterCombatEnd` 入口取值，否则会多出这些消耗）。
    #[serde(default, skip_serializing_if = "Vec::is_empty")]
    pub consumes_rng: Vec<String>,
    /// 一句话依据（原版类名 + 行为），不含源码摘录。
    pub basis: String,
    /// 条件是否已知满足：`Some(true)` 满足、`Some(false)` 不满足、`None` 由原版战后段自己判断（内核不判）。
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub condition_met: Option<bool>,
}

#[derive(Clone, Debug, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct CombatTerminalSummary {
    pub schema: u32,
    /// 战斗是否已判出胜负（只有 `CombatEnded` 才有摘要，恒为 true；留着给常驻句柄在别的时刻调用）。
    pub ended: bool,
    pub won: bool,
    pub hp: ValueDelta,
    pub max_hp: ValueDelta,
    pub gold: GoldSummary,
    pub potion_slots: Vec<PotionSlotSummary>,
    /// 内核的 10 类成长计数（整场累计；从中途导入时只含导入之后的部分，除非导入的状态带了 `growthRewards`）。
    pub growth: GrowthCounters,
    pub deck: DeckSummary,
    pub relics: Vec<RelicSummary>,
    pub rng: RngSummary,
    /// 终局时场上「原版战后段会改变跨战状态」的遗物 / 能力 / 牌 / 遭遇（只列名字与依据，内核不执行）。
    /// 败局为空（原版败局不走 `EndCombatInternal`）。覆盖范围见 `POST_COMBAT_COVERAGE`。
    pub post_combat_pending: Vec<PostCombatEntry>,
    pub post_combat_coverage: String,
}

/// 「需要战后段处理」清单的覆盖说明。
pub const POST_COMBAT_COVERAGE: &str = "按 v0.114.0 原版读码：覆盖 Models.Relics / Powers / Cards 里覆写 AfterCombatEnd、\
AfterCombatVictoryEarly、AfterCombatVictory 且会改跨战状态的全部类（只重置战斗内状态或只改显示的不列），\
外加 CombatRoom.OnCombatEnded 的金币比例与 HeistPower / SwipePower 死亡时加的额外奖励。\
不覆盖：奖励界面本身（RewardsSet、ModifyRewards、AfterRewardTaken）、跑局修正（RunModel.OnCombatFinished）、\
存档与成就、多人专属内容。";

/// 原版战后段里会改跨战状态的遗物（v0.114.0 读码）。
fn relic_post_combat(id: RelicId) -> Option<(&'static str, &'static [&'static str], &'static [&'static str], &'static str)> {
    Some(match id {
        RelicId::BurningBlood => ("AfterCombatVictory", &["hp"], &[], "BurningBlood：胜利且存活时回复生命"),
        RelicId::BlackBlood => ("AfterCombatVictory", &["hp"], &[], "BlackBlood：胜利且存活时回复生命"),
        RelicId::MeatOnTheBone => (
            "AfterCombatVictoryEarly",
            &["hp"],
            &[],
            "MeatOnTheBone：胜利且存活、生命不高于一半时回复生命",
        ),
        RelicId::ChosenCheese => ("AfterCombatEnd", &["maxHp"], &[], "ChosenCheese：每场战斗结束加最大生命"),
        RelicId::PumpkinCandle => ("AfterCombatEnd", &["relicCounter"], &[], "PumpkinCandle：剩余场数 KindleCount 减 1（不低于 0）"),
        RelicId::WongosMysteryTicket => (
            "AfterCombatEnd",
            &["relicCounter"],
            &[],
            "WongosMysteryTicket：CombatsFinished 加 1",
        ),
        RelicId::FishingRod => (
            "AfterCombatEnd",
            &["relicCounter", "deck"],
            &["NonCombatGeneration"],
            "FishingRod：普通战后 CombatsSeen 加 1，逢周期随机升级一张牌组牌",
        ),
        RelicId::ToyBox => (
            "AfterCombatEnd",
            &["relicCounter", "relicSet"],
            &[],
            "ToyBox：未用完时 CombatsSeen 加 1，逢周期熔掉一件蜡制遗物",
        ),
        RelicId::SwordOfStone => (
            "AfterCombatVictory",
            &["relicCounter", "relicSet"],
            &[],
            "SwordOfStone：精英战胜利 ElitesDefeated 加 1，达到次数换成 SwordOfJade",
        ),
        RelicId::WarHammer => (
            "AfterCombatVictory",
            &["deck"],
            &["NonCombatGeneration"],
            "WarHammer：精英战胜利随机升级若干张牌组牌",
        ),
        RelicId::PaelsTooth => (
            "AfterCombatEnd",
            &["deck", "relicCounter"],
            &["Rewards"],
            "PaelsTooth：存活且有存牌时随机取回一张加入牌组并升级",
        ),
        _ => return None,
    })
}

fn power_post_combat(id: PowerId) -> Option<(&'static str, &'static [&'static str], &'static [&'static str], &'static str)> {
    Some(match id {
        PowerId::ImprovementPower => (
            "AfterCombatEnd",
            &["deck"],
            &["CombatCardSelection"],
            "ImprovementPower（MadScience）：按层数随机升级牌组里可升级的牌",
        ),
        PowerId::ForbiddenGrimoirePower => (
            "AfterCombatEnd",
            &["reward"],
            &[],
            "ForbiddenGrimoirePower：按层数加删牌额外奖励",
        ),
        PowerId::RoyaltiesPower => ("AfterCombatEnd", &["reward", "gold"], &[], "RoyaltiesPower：加一份金币额外奖励"),
        _ => return None,
    })
}

/// 原版跨战计数（遗物的 `[SavedProperty]`）→ 内核私有字段键。键名与上游抓取器 / 宿主补充抓取写的一致
/// （原版字段名与内核键不同的几件按抓取器的映射：HappyFlower、Pendulum、PollinousCore、SwordOfStone、
/// VenerableTeaSet、WongosMysteryTicket.GaveRelic、PaelsTooth）。只放与战斗或跨战结算有关的；纯外观
/// （Byrdine.Hair、PaelsLegion.Skin 等）和只在商店 / 事件 / 宝箱房用的照样列出、多半未追踪。
pub fn relic_persistent_fields(id: RelicId) -> &'static [(&'static str, &'static str)] {
    match id {
        RelicId::ArchaicTooth => &[("StarterCard", "ArchaicTooth._serializableStarterCard"), ("AncientCard", "ArchaicTooth._serializableAncientCard")],
        RelicId::BathRobes => &[("WasUsed", "BathRobes._wasUsed")],
        RelicId::BoneTea => &[("CombatsLeft", "BoneTea._combatsLeft")],
        RelicId::BookOfFiveRings => &[("CardsAdded", "BookOfFiveRings._cardsAdded")],
        RelicId::Byrdine => &[("Hair", "Byrdine._hair")],
        RelicId::Byrdpip => &[("Skin", "Byrdpip._skin"), ("SwoopsPlayed", "Byrdpip._swoopsPlayed")],
        RelicId::DustyTome => &[("AncientCard", "DustyTome._ancientCard")],
        RelicId::EmberTea => &[("CombatsLeft", "EmberTea._combatsLeft")],
        RelicId::FakeHappyFlower => &[("TurnsSeen", "FakeHappyFlower._turnsSeen")],
        RelicId::FakeVenerableTeaSet => &[("GainEnergyInNextCombat", "FakeVenerableTeaSet._isArmed")],
        RelicId::FishingRod => &[("CombatsSeen", "FishingRod.<CombatsSeen>k__BackingField")],
        RelicId::FurCoat => &[("FurCoatActIndex", "FurCoat._actIndex")],
        RelicId::GalacticDust => &[("StarsSpent", "GalacticDust._starsSpent")],
        RelicId::Girya => &[("TimesLifted", "Girya._timesLifted")],
        RelicId::GoldenCompass => &[("GoldenPathAct", "GoldenCompass._goldenPathAct")],
        RelicId::HappyFlower => &[("TurnsSeen", "HappyFlower._turnCounter")],
        RelicId::IronClub => &[("CardsPlayed", "IronClub._cardsPlayed")],
        RelicId::JossPaper => &[("CardsExhausted", "JossPaper._cardsExhausted")],
        RelicId::LastingCandy => &[("CombatRewardsSeen", "LastingCandy._combatRewardsSeen")],
        RelicId::LavaLamp => &[("TookDamageThisCombat", "LavaLamp._tookDamageThisCombat")],
        RelicId::LavaRock => &[("HasTriggered", "LavaRock._hasTriggered")],
        RelicId::LizardTail => &[("WasUsed", "LizardTail._wasUsed")],
        RelicId::MawBank => &[("HasItemBeenBought", "MawBank._hasItemBeenBought")],
        RelicId::Nunchaku => &[("AttacksPlayed", "Nunchaku._attacksPlayed")],
        RelicId::PaelsLegion => &[("Skin", "PaelsLegion._skin")],
        RelicId::PaelsTooth => &[("SerializableCards", "PaelsTooth._removedCards")],
        RelicId::PaelsWing => &[("RewardsSacrificed", "PaelsWing._rewardsSacrificed")],
        RelicId::PenNib => &[("AttacksPlayed", "PenNib._attacksPlayed")],
        RelicId::Pendulum => &[("TurnsSeen", "Pendulum._turnCounter")],
        RelicId::PollinousCore => &[("TurnsSeen", "PollinousCore._handsSeen")],
        RelicId::PumpkinCandle => &[("KindleCount", "PumpkinCandle._kindleCount")],
        RelicId::SeaGlass => &[("CharacterId", "SeaGlass._characterId")],
        RelicId::SilkenTress => &[("IsUsed", "SilkenTress._isUsed")],
        RelicId::SilverCrucible => &[("TimesUsed", "SilverCrucible._timesUsed"), ("TreasureRoomsEntered", "SilverCrucible._treasureRoomsEntered")],
        RelicId::SwordOfStone => &[("ElitesDefeated", "SwordOfStone._eliteVictories")],
        RelicId::TeaOfDiscourtesy => &[("CombatsLeft", "TeaOfDiscourtesy._combatsLeft")],
        RelicId::TouchOfOrobas => &[("StarterRelic", "TouchOfOrobas._starterRelic"), ("UpgradedRelic", "TouchOfOrobas._upgradedRelic")],
        RelicId::ToyBox => &[("CombatsSeen", "ToyBox.<CombatsSeen>k__BackingField")],
        RelicId::TuningFork => &[("SkillsPlayed", "TuningFork._skillsPlayed")],
        RelicId::VenerableTeaSet => &[("GainEnergyInNextCombat", "VenerableTeaSet._isArmed")],
        RelicId::WingedBoots => &[("TimesUsed", "WingedBoots._timesUsed")],
        RelicId::WongosMysteryTicket => &[("CombatsFinished", "WongosMysteryTicket._combatsFinished"), ("GaveRelic", "WongosMysteryTicket._gaveRelics")],
        RelicId::Wuppy => &[("CurrentHp", "Wuppy._currentHp"), ("MaxHp", "Wuppy._maxHp")],
        _ => &[],
    }
}

fn field_map_dto(m: &FieldMap) -> BTreeMap<String, FieldValueDto> {
    m.entries().iter().map(|(k, v)| (k.to_string(), export_field_value(v))).collect()
}

fn int_of(v: &FieldValue) -> Option<i32> {
    match v {
        FieldValue::Int(x) | FieldValue::NullableInt(Some(x)) => Some(*x),
        _ => None,
    }
}

fn field_changes(start: Option<&FieldMap>, end: Option<&FieldMap>) -> Vec<FieldChange> {
    let empty = FieldMap::new();
    let a = start.unwrap_or(&empty);
    let b = end.unwrap_or(&empty);
    let mut keys: Vec<&str> = a.entries().iter().map(|(k, _)| k.as_ref()).collect();
    for (k, _) in b.entries() {
        if !keys.contains(&k.as_ref()) {
            keys.push(k.as_ref());
        }
    }
    keys.sort_unstable();
    let mut out = Vec::new();
    for k in keys {
        let (va, vb) = (a.get(k), b.get(k));
        if va == vb {
            continue;
        }
        let int_delta = match (va.and_then(int_of), vb.and_then(int_of)) {
            (Some(x), Some(y)) => Some(y.saturating_sub(x)),
            (None, Some(y)) if va.is_none() => Some(y),
            _ => None,
        };
        out.push(FieldChange {
            key: k.to_owned(),
            start: va.map(export_field_value),
            end: vb.map(export_field_value),
            int_delta,
        });
    }
    out
}

fn card_private_fields<'a>(state: &'a BattleState, c: &CardInst) -> Option<&'a FieldMap> {
    state.card_ext(c.ext_index).map(|e| &e.private_fields)
}

fn card_brief(state: &BattleState, c: &CardInst) -> DeckCardBrief {
    let ext = state.card_ext(c.ext_index);
    let ench = ext.and_then(|e| e.enchantment.as_ref());
    DeckCardBrief {
        handle: c.handle.0 as i32,
        card_id: c.id.model_id_str().to_owned(),
        upgrade_level: c.upgrade_level,
        enchantment_id: ench.map(|e| e.id.model_id_str().to_owned()),
        enchantment_amount: ench.map(|e| e.amount),
        private_fields: ext.map(|e| field_map_dto(&e.private_fields)).unwrap_or_default(),
    }
}

fn baseline_brief(c: &BaselineCard) -> DeckCardBrief {
    DeckCardBrief {
        handle: c.handle.0 as i32,
        card_id: c.id.model_id_str().to_owned(),
        upgrade_level: c.upgrade_level,
        enchantment_id: c.enchantment.as_ref().map(|e| e.id.model_id_str().to_owned()),
        enchantment_amount: c.enchantment.as_ref().map(|e| e.amount),
        private_fields: field_map_dto(&c.private_fields),
    }
}

fn deck_summary(base: &TerminalBaseline, end: &BattleState, stolen: &[CardHandle]) -> DeckSummary {
    let mut changes = Vec::new();
    for rc in &base.deck {
        let h = rc.handle;
        let still = end.player.deck.contains(&h);
        let ec = if still { end.card(h) } else { None };
        let Some(ec) = ec else {
            let reason = if stolen.contains(&h) { "stolenBySwipe" } else { "other" };
            changes.push(DeckCardChange {
                kind: "removed".to_owned(),
                handle: h.0 as i32,
                start: Some(baseline_brief(rc)),
                end: None,
                field_changes: Vec::new(),
                reason: Some(reason.to_owned()),
            });
            continue;
        };
        let mk = |kind: &'static str, fc: Vec<FieldChange>| DeckCardChange {
            kind: kind.to_owned(),
            handle: h.0 as i32,
            start: Some(baseline_brief(rc)),
            end: Some(card_brief(end, ec)),
            field_changes: fc,
            reason: None,
        };
        if rc.id != ec.id {
            changes.push(mk("transformed", Vec::new()));
            continue;
        }
        if rc.upgrade_level != ec.upgrade_level {
            changes.push(mk("upgraded", Vec::new()));
        }
        let re = rc.enchantment.as_ref();
        let ee = end.card_ext(ec.ext_index).and_then(|e| e.enchantment.as_ref());
        if re.map(|e| (e.id, e.amount, &e.private_fields)) != ee.map(|e| (e.id, e.amount, &e.private_fields)) {
            changes.push(mk("enchantmentChanged", Vec::new()));
        }
        let fc = field_changes(Some(&rc.private_fields), card_private_fields(end, ec));
        if !fc.is_empty() {
            changes.push(mk("fieldsChanged", fc));
        }
    }
    for &h in &end.player.deck {
        if base.card(h).is_some() {
            continue;
        }
        if let Some(ec) = end.card(h) {
            changes.push(DeckCardChange {
                kind: "added".to_owned(),
                handle: h.0 as i32,
                start: None,
                end: Some(card_brief(end, ec)),
                field_changes: Vec::new(),
                reason: None,
            });
        }
    }
    let returned = end
        .semantic_history
        .thief_returned_deck_cards
        .iter()
        .filter_map(|&h| end.card(h).map(|c| card_brief(end, c)))
        .collect();
    DeckSummary {
        start_count: base.deck.len(),
        end_count: end.player.deck.len(),
        end: end.player.deck.iter().filter_map(|&h| end.card(h).map(|c| card_brief(end, c))).collect(),
        changes,
        returned_by_thief_death: returned,
    }
}

/// 遗物按（ID，同 ID 名次）对应开战与终局。
fn relic_summaries(base: &TerminalBaseline, end: &BattleState) -> Vec<RelicSummary> {
    let mut out = Vec::with_capacity(end.player.relics.len());
    for (i, r) in end.player.relics.iter().enumerate() {
        let rank = end.player.relics[..i].iter().filter(|x| x.id == r.id).count();
        let start = base.relics.iter().filter(|x| x.id == r.id).nth(rank);
        let persistent_fields = relic_persistent_fields(r.id)
            .iter()
            .map(|&(property, kernel_key)| {
                let e = r.private_fields.get(kernel_key);
                let s = start.and_then(|s| s.private_fields.get(kernel_key));
                RelicPersistentField {
                    property: property.to_owned(),
                    kernel_key: kernel_key.to_owned(),
                    end: e.map(export_field_value),
                    start: s.map(export_field_value),
                    changed: e != s,
                }
            })
            .collect();
        out.push(RelicSummary {
            index: i,
            relic_id: r.id.model_id_str().to_owned(),
            stack_count: r.stack_count,
            is_wax: r.is_wax,
            is_melted: r.is_melted,
            present_at_start: start.is_some(),
            persistent_fields,
            changed_private_fields: field_changes(start.map(|s| &s.private_fields), Some(&r.private_fields)),
        });
    }
    out
}

fn rng_summary(base: &TerminalBaseline, end: &BattleState) -> RngSummary {
    let run = RunRngType::ALL
        .iter()
        .map(|&t| {
            let (s, e) = (base.run_rng_counters[t as usize], end.run_rngs.get(t).counter);
            RngCounter { stream: t.as_pascal_str().to_owned(), start: s, end: e, consumed: e - s }
        })
        .collect();
    let player = PlayerRngType::ALL
        .iter()
        .map(|&t| {
            let (s, e) = (base.player_rng_counters[t as usize], end.player_rngs.get(t).counter);
            RngCounter { stream: t.as_pascal_str().to_owned(), start: s, end: e, consumed: e - s }
        })
        .collect();
    RngSummary { run, player }
}

fn potion_slots(base: &TerminalBaseline, end: &BattleState) -> Vec<PotionSlotSummary> {
    let n = end.player.potion_slots.len().max(base.potion_slots.len());
    (0..n)
        .map(|i| {
            let s = base.potion_slots.get(i).copied().flatten();
            let e = end.player.potion_slots.get(i).copied().flatten();
            let generated = e.is_some() && i < 16 && (end.player.combat_generated_potion_mask >> i) & 1 == 1;
            let status = match (e, generated) {
                (None, _) => "empty",
                (Some(_), true) => "generated",
                (Some(_), false) => "original",
            };
            PotionSlotSummary {
                slot: i,
                start: s.map(|p| p.model_id_str().to_owned()),
                end: e.map(|p| p.model_id_str().to_owned()),
                status: status.to_owned(),
                generated_in_combat: generated,
            }
        })
        .collect()
}

#[allow(clippy::too_many_arguments)]
fn entry(
    source_kind: &str,
    id: String,
    hook: &str,
    affects: &[&str],
    consumes_rng: &[&str],
    basis: &str,
    condition_met: Option<bool>,
) -> PostCombatEntry {
    PostCombatEntry {
        source_kind: source_kind.to_owned(),
        id,
        hook: hook.to_owned(),
        affects: affects.iter().map(|s| (*s).to_owned()).collect(),
        consumes_rng: consumes_rng.iter().map(|s| (*s).to_owned()).collect(),
        basis: basis.to_owned(),
        condition_met,
    }
}

fn post_combat_pending(end: &BattleState, won: bool) -> Vec<PostCombatEntry> {
    let mut out = Vec::new();
    if !won {
        return out;
    }
    let room = end.static_ctx.room_type;
    let alive = end.player_creature().is_some_and(|c| c.is_alive());
    for r in &end.player.relics {
        if r.is_wax && r.is_melted {
            continue;
        }
        if let Some((hook, affects, rng, basis)) = relic_post_combat(r.id) {
            let condition_met = match r.id {
                RelicId::BurningBlood | RelicId::BlackBlood => Some(alive),
                RelicId::MeatOnTheBone => Some(alive && end.player.current_hp.saturating_mul(2) <= end.player.max_hp),
                RelicId::SwordOfStone | RelicId::WarHammer => Some(room == RoomType::Elite),
                RelicId::FishingRod => (room != RoomType::Monster).then_some(false),
                _ => None,
            };
            out.push(entry("Relic", r.id.model_id_str().to_owned(), hook, affects, rng, basis, condition_met));
        }
    }
    if let Some(pc) = end.player_creature() {
        for p in &pc.powers {
            if let Some((hook, affects, rng, basis)) = power_post_combat(p.id) {
                out.push(entry("Power", p.id.model_id_str().to_owned(), hook, affects, rng, basis, Some(p.amount > 0)));
            }
        }
    }
    let guilty = end
        .player
        .deck
        .iter()
        .filter(|&&h| end.card(h).is_some_and(|c| c.id == CardId::Guilty))
        .count();
    if guilty > 0 {
        out.push(entry(
            "Card",
            CardId::Guilty.model_id_str().to_owned(),
            "AfterCombatEnd",
            &["deck"],
            &[],
            "Guilty：在牌组里时 CombatsSeen 加 1，满 5 场从牌组移除",
            None,
        ));
    }
    // 连锁：战后段往牌组里加牌（PaelsTooth）时，对「牌进牌组」有反应的遗物会跟着结算；LuckyFysh 的金币又会触发
    // DragonFruit。这些只在前一项真的加了牌时发生，条件由原版判断（conditionMet 留空）。
    let adds_to_deck = out.iter().any(|e| e.id == RelicId::PaelsTooth.model_id_str());
    if adds_to_deck {
        let has = |id: RelicId| end.player.relics.iter().any(|r| r.id == id && !(r.is_wax && r.is_melted));
        let chained: [(RelicId, &[&str], &str); 4] = [
            (RelicId::LuckyFysh, &["gold"], "LuckyFysh：有牌进牌组时得金币（连锁自战后段加牌）"),
            (RelicId::BingBong, &["deck"], "BingBong：有牌进牌组时再加一张复制（连锁自战后段加牌）"),
            (RelicId::BookOfFiveRings, &["relicCounter", "hp"], "BookOfFiveRings：牌进牌组计数，满数回复生命（连锁自战后段加牌）"),
            (RelicId::DarkstonePeriapt, &["maxHp"], "DarkstonePeriapt：诅咒进牌组时加最大生命（连锁自战后段加牌）"),
        ];
        for (id, affects, basis) in chained {
            if has(id) {
                out.push(entry("Relic", id.model_id_str().to_owned(), "AfterCardChangedPiles(连锁)", affects, &[], basis, None));
            }
        }
        if has(RelicId::LuckyFysh) && has(RelicId::DragonFruit) {
            out.push(entry(
                "Relic",
                RelicId::DragonFruit.model_id_str().to_owned(),
                "AfterGoldGained(连锁)",
                &["maxHp"],
                &[],
                "DragonFruit：得金币时加最大生命（连锁自 LuckyFysh）",
                None,
            ));
        }
    }
    if end.gold_was_stolen {
        out.push(entry("Encounter", end.static_ctx.encounter_id.clone(), "CombatRoom.OnCombatEnded", &["gold", "reward"], &[], "GremlinMercNormal.MarkGoldStolen：偷过金币后战后金币掉落比例改变", Some(true)));
    }
    if end.semantic_history.gold_recoverable_on_victory > 0 {
        out.push(entry("Power", PowerId::HeistPower.model_id_str().to_owned(), "BeforeDeath(额外奖励)", &["gold", "reward"], &[], "HeistPower：持有者死亡时加一份偷回的金币奖励，数额见 gold.recoverableOnVictory", Some(true)));
    }
    if !end.semantic_history.thief_returned_deck_cards.is_empty() {
        out.push(entry("Power", PowerId::SwipePower.model_id_str().to_owned(), "BeforeDeath(额外奖励)", &["deck", "reward"], &[], "SwipePower：持有者死亡时把牌登记回跑局并加一份特殊卡牌奖励，奖励界面领取时才进牌组（会触发 AfterCardChangedPiles 连锁），牌见 deck.returnedByThiefDeath", Some(true)));
    }
    out
}

/// 构造终局摘要。`root` 是导入后、执行动作之前的状态，`end` 是当前状态（通常是 `CombatEnded` 那一刻）。
/// `won` 取引擎返回的 `StepOutcome::CombatEnded { won }`。
pub fn build_terminal_summary(root: &BattleState, end: &BattleState, won: bool) -> CombatTerminalSummary {
    build_terminal_summary_with_baseline(&TerminalBaseline::from_state(root), end, won)
}

/// 用导入时记下的基线（`end.static_ctx.terminal_baseline`）构造终局摘要；状态不是导入来的（没有基线）时返回 None。
/// 单步出口与常驻句柄的终局导出都走这里，不需要另外传根状态。
pub fn build_terminal_summary_from_import(end: &BattleState, won: bool) -> Option<CombatTerminalSummary> {
    let base = end.static_ctx.terminal_baseline.as_deref()?;
    Some(build_terminal_summary_with_baseline(base, end, won))
}

pub fn build_terminal_summary_with_baseline(
    base: &TerminalBaseline,
    end: &BattleState,
    won: bool,
) -> CombatTerminalSummary {
    let mut stolen_all: Vec<CardHandle> = end.semantic_history.thief_returned_deck_cards.clone();
    for c in &base.deck {
        let h = c.handle;
        if !end.player.deck.contains(&h)
            && end.card(h).is_some_and(|c| c.pile == sts2_types::PileType::None)
            && !stolen_all.contains(&h)
            && swipe_holds(end, h)
        {
            stolen_all.push(h);
        }
    }
    CombatTerminalSummary {
        schema: TERMINAL_SUMMARY_SCHEMA,
        ended: !end.is_in_progress,
        won,
        hp: ValueDelta::new(base.hp, end.player.current_hp),
        max_hp: ValueDelta::new(base.max_hp, end.player.max_hp),
        gold: GoldSummary {
            start: base.gold,
            end: end.player.gold,
            delta: end.player.gold.saturating_sub(base.gold),
            recoverable_on_victory: end.semantic_history.gold_recoverable_on_victory,
            gold_was_stolen: end.gold_was_stolen,
        },
        potion_slots: potion_slots(base, end),
        growth: end.semantic_history.growth_rewards,
        deck: deck_summary(base, end, &stolen_all),
        relics: relic_summaries(base, end),
        rng: rng_summary(base, end),
        post_combat_pending: post_combat_pending(end, won),
        post_combat_coverage: POST_COMBAT_COVERAGE.to_owned(),
    }
}

/// 牌组牌 `h` 是否被盗贼偷走：小偷死了（记账里有）、小偷还在场（SwipePower 还在），或小偷已逃走
/// （逃走时能力被清掉，按「场上出现过 ThievingHopper、这张牌组牌离开了牌组且不在任何牌堆」判断）。
fn swipe_holds(end: &BattleState, h: CardHandle) -> bool {
    if end.semantic_history.thief_returned_deck_cards.contains(&h) {
        return true;
    }
    if end
        .escaped_handles
        .iter()
        .filter_map(|&eh| end.creature(eh))
        .any(|c| c.monster_id == Some(sts2_types::MonsterId::ThievingHopper))
    {
        return true;
    }
    end.creatures.iter().any(|c| {
        c.powers.iter().any(|p| {
            p.id == PowerId::SwipePower
                && p.ext_index
                    .and_then(|i| end.power_extensions.get(i as usize))
                    .and_then(|e| e.private_fields.get("SwipePower.<StolenCard>k__BackingField"))
                    .and_then(int_of_handle)
                    == Some(h.0 as i32)
        })
    })
}

fn int_of_handle(v: &FieldValue) -> Option<i32> {
    match v {
        FieldValue::CardHandle(x) | FieldValue::Int(x) | FieldValue::NullableInt(Some(x)) => Some(*x),
        _ => None,
    }
}
