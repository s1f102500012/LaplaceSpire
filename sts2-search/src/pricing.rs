//! 跨战斗资源定价：把终局生命、最大生命、药水、金币、复活等「战斗之外还要用的资源」折成分数的全部参数。
//!
//! 上层系统每场战斗前算出这一场的资源边际价值，整体或部分下发（策略键 `pricing`）；没给的字段取缺省，
//! 缺省值逐项等于收拢前写死在求解器里的常量与规则（单元测试钉住），所以不带 `pricing` 时行为逐位不变。
//!
//! 单位：centi = 百分之一点生命（求解器的整场结算 `V = 长期生命差 − 药水机会成本` 以 centi 计）；
//! 药水价值沿用整点生命（与按种类的阈值覆盖 `potionHpThresholdOverrides`、成长单价 `growthBudgets` 同一粒度）。
//!
//! 结构分两层：[`ResourcePricing`] 是请求里的样子（可序列化、每个字段有缺省）；[`ResolvedPricing`] 是在根上
//! 按这一场的首领折算规则解出来的数值，冻结进 `RootEvalBaseline::pricing`，求解器各处都从那里取。
//! 字段表、原来写在哪、上界剪枝在非缺省定价下怎样处理，见 `docs/RESOURCE-PRICING-2026-12-01.md`。

use crate::eval::BossHpRelief;
use serde::{Deserialize, Deserializer, Serialize};
use std::collections::BTreeMap;
use std::sync::Arc;
use sts2_types::PotionId;

/// 终局生命价值整表的反序列化：非空、每项 ≥ 前一项（单调不减），否则报错（导入时拒绝）。
fn de_hp_table<'de, D: Deserializer<'de>>(d: D) -> Result<Option<Vec<i32>>, D::Error> {
    let v: Option<Vec<i32>> = Option::deserialize(d)?;
    if let Some(t) = &v {
        validate_hp_table(t).map_err(serde::de::Error::custom)?;
    }
    Ok(v)
}

/// 终局生命价值整表的校验：非空、单调不减（上界剪枝的无损性依赖它）。
pub fn validate_hp_table(t: &[i32]) -> Result<(), String> {
    if t.is_empty() {
        return Err("pricing.hpValueTableCenti 不能为空".to_owned());
    }
    if let Some(i) = t.windows(2).position(|w| w[1] < w[0]) {
        return Err(format!(
            "pricing.hpValueTableCenti 必须单调不减：下标 {} 的 {} 小于下标 {} 的 {}",
            i + 1,
            t[i + 1],
            i,
            t[i]
        ));
    }
    Ok(())
}

/// 每点终局生命的权重（centi / 点），按这一场的首领折算规则取一档。
#[derive(Clone, Copy, Debug, Eq, PartialEq, Serialize, Deserialize)]
#[serde(rename_all = "camelCase", default, deny_unknown_fields)]
pub struct HpWeightTable {
    /// 普通 / 精英 / 事件，以及打成 `MinimizeHpLoss` 的首领。原 `persistent_hp_scale` 的 100。
    pub normal: i32,
    /// 第 1、2 幕首领（打完幕末回血）。原 35。
    pub act_clear: i32,
    /// 最终首领（打完整局结束）。原 20。
    pub run_ending: i32,
}

impl Default for HpWeightTable {
    fn default() -> Self {
        Self { normal: 100, act_clear: 35, run_ending: 20 }
    }
}

impl HpWeightTable {
    #[inline]
    pub const fn get(&self, relief: BossHpRelief) -> i32 {
        match relief {
            BossHpRelief::None => self.normal,
            BossHpRelief::ActClearHeal => self.act_clear,
            BossHpRelief::RunEnding => self.run_ending,
        }
    }
}

/// 药水按种类的三档缺省价值（整点生命）。槽位价与 `potionHpThresholdOverrides` 都没给时用。
#[derive(Clone, Copy, Debug, Eq, PartialEq, Serialize, Deserialize)]
#[serde(rename_all = "camelCase", default, deny_unknown_fields)]
pub struct PotionTierCost {
    /// 普通药水；血药按 max(普通, 最大生命 × 20% + 1)。原 `POTION_MINIMUM_HP_SAVED` = 9。
    pub normal: i32,
    /// 液态记忆、澄澈等。原 `POTION_ELEVATED_VALUE_HP_SAVED` = 14。
    pub elevated: i32,
    /// 迅捷、赌徒酿等；龙涎香按 max(高价, ⌈最大生命 × 40%⌉)。原 `POTION_HIGH_VALUE_HP_SAVED` = 18。
    pub high: i32,
}

impl Default for PotionTierCost {
    fn default() -> Self {
        Self { normal: 9, elevated: 14, high: 18 }
    }
}

/// 一场战斗的资源定价（策略键 `pricing`）。所有字段可省，省掉取缺省（= 收拢前的常量）。
#[derive(Clone, Debug, PartialEq, Serialize, Deserialize)]
#[serde(rename_all = "camelCase", default, deny_unknown_fields)]
pub struct ResourcePricing {
    /// 每点终局生命的权重表（centi / 点），按首领折算规则取一档。
    pub hp_centi_per_point: HpWeightTable,
    /// 直接给定这一场每点终局生命的权重（centi / 点）。给了就顶掉 `hpCentiPerPoint` 里本场那一档
    /// （本场那一档 = 按房间类型与 `actTransitionBossHpStrategy` / `finalBossHpStrategy` 解出的档）。
    /// 节点分里 `bossMidCombatFullHp` 打开时中途按 `normal` 档计，不受这里影响。
    pub hp_centi_per_point_override: Option<i32>,
    /// 每 +1 最大生命的价值（centi）。原 `MAX_HP_GAIN_WEIGHT_CENTI` = 200。喂食（Feed）的增益另由成长单价计，不在这里。
    pub max_hp_gain_centi: i32,
    /// 每 −1 最大生命的代价（centi）。原 `MAX_HP_LOSS_WEIGHT_CENTI` = 100。
    pub max_hp_loss_centi: i32,
    /// 最终首领战也计最大生命的增减（缺省 false = 原规则：最终首领不计）。
    pub max_hp_counts_on_run_ending: bool,
    /// 每 1 金币的价值（centi）。缺省 0 = 不计金币（原行为）。按整场金币净变化折成整点生命后并入长期生命差，
    /// 见 [`ResolvedPricing::gold_credit_hp`]。
    pub gold_centi_per_point: i32,
    /// 按槽位给的开战药水价值（整点生命），下标 = 药水栏位。某栏给了数就用它，`null` 或越界回退到
    /// 按种类（`potionHpThresholdOverrides`，再回退 `potionTierCost` 与龙涎香 / 血药 / 药水形石头的规则）。
    /// 只作用于开战时有药的栏；夹在 0..=32767。
    pub potion_slot_cost: Vec<Option<i32>>,
    /// 按槽位给的开战药水价值，厘生命（centi，1 点 = 100）。某栏给了就顶掉同一栏的 `potionSlotCost`，
    /// 终选、现任解与上界按厘精确计；节点里的整点累计（束内排序、转置支配比较用）取四舍五入、
    /// 正数至少 1 点（保证「付费 / 免费」的判定与厘值一致）。夹在 0..=3_276_700。
    pub potion_slot_cost_centi: Vec<Option<i32>>,
    /// 药水按种类的三档缺省价值。
    pub potion_tier_cost: PotionTierCost,
    /// 最终首领战每瓶付费药的代价（centi）。原 `RUN_ENDING_POTION_TIE_BREAK_CENTI` = 50。
    pub run_ending_potion_centi: i32,
    /// 补给抵扣后的药水机会成本下限（centi）。原 `REPLACED_POTION_FLOOR_CENTI` = 50。
    pub replaced_potion_floor_centi: i32,
    /// 每次炼制（Alchemize）补回的价值（centi）。原 9 点 = 900。
    pub alchemize_refill_centi: i32,
    /// 开战药水栏满、预计有药水掉落时，第一瓶药的抵扣额（整点生命）。原 9。
    /// `potionRewardReplacementHpCredit`（顶层，宿主直接给出的预测结果）给了时以它为准。
    pub potion_reward_credit: i32,
    /// 预测掉落（`predictPotionReward`）时普通 / 首领战的掉落概率。原 0.40。
    pub potion_reward_chance: f32,
    /// 精英战在上面基础上加的掉落概率。原 0.125。
    pub potion_reward_elite_bonus: f32,
    /// 复活惩罚：被复活来源救回的生命按 (1 + 百分比 / 100) 倍扣掉。原 `DEATH_SAVE_PREMIUM_PERCENT` = 900。
    pub death_save_premium_percent: i32,
    /// 终局生命的价值整表（centi），下标 = 终局生命（0 到最大生命，越界按两端取），必须单调不减（导入时校验，
    /// 不单调报错）。给了就顶掉上面的线性权重（`hpCentiPerPoint` / `hpCentiPerPointOverride`）：
    /// 长期生命差里的生命项 = 表[终局生命 + 战后遗物回血 − 复活回血] − 表[开战生命]。缺省不给 = 线性。
    #[serde(deserialize_with = "de_hp_table")]
    pub hp_value_table_centi: Option<Vec<i32>>,
    /// 未胜（战败、或到回合上限仍没打完）时的整场价值 V（centi，相对开战）。给了就顶掉按终局生命与药水的结算；
    /// 胜负仍在 V 之前按字典序比较，所以它只决定未胜路线之间与评测口径里的数。缺省不给 = 原行为。
    pub defeat_value_centi: Option<i32>,
    /// 内部的首领折算（缺省开 = 原行为）：幕末 / 最终首领的生命按 35% / 20% 计（`hpCentiPerPoint` 的两档）、
    /// 最终首领战付费药只按 `runEndingPotionCenti` 计、最终首领战不计最大生命增减。外部定价已经含了首领与幕末回血时
    /// 关掉：三档生命权重都取 `normal`（或 `hpCentiPerPointOverride`），药水与最大生命照常计价。
    pub internal_boss_adjustments: bool,
    /// 节点分与遗物目标里按房间类型的首领折算启发式（缺省 `null` = 跟随：`internalBossAdjustments` 开且没给
    /// `hpValueTableCenti` 时开，即缺省定价下开 = 原行为）。关掉时这些地方一律按普通战（`BossHpRelief::None`）算：
    /// 节点分里未挡来伤的首领折算（最终首领 /4、幕末首领 /5，致死仍按全额）与中途生命项取的那一档、
    /// 肉骨头阈值回血的长期价值（幕末 ÷5、最终首领 0）。首领战的节奏启发式（Offense 模式 55%、
    /// 首领 28 回合截断、首领节奏搜索）不属于定价口径，不受影响。
    pub internal_boss_heuristics: Option<bool>,
    /// 战斗中生成、终局仍在栏里的药水是否计价值（缺省 false = 计 0，原行为）。打开时按种类计价
    /// （`potionHpThresholdOverrides` → `potionTierCost`），最多计开战时空栏数那么多瓶（取价值最高的）。
    pub generated_potion_credit: bool,
    /// 成长牌按牌实例的「每次成长」单价（centi；键 = 根状态里的牌柄）。**只留字段，求解器暂不读**：
    /// 内核只按类别累计成长次数（`GrowthCounters`），不追踪每张牌实例各成长了几次；按类别的单价仍用顶层 `growthBudgets`。
    pub growth_centi_per_card_instance: BTreeMap<u32, i32>,
}

impl Default for ResourcePricing {
    fn default() -> Self {
        Self {
            hp_centi_per_point: HpWeightTable::default(),
            hp_centi_per_point_override: None,
            max_hp_gain_centi: 200,
            max_hp_loss_centi: 100,
            max_hp_counts_on_run_ending: false,
            gold_centi_per_point: 0,
            potion_slot_cost: Vec::new(),
            potion_slot_cost_centi: Vec::new(),
            potion_tier_cost: PotionTierCost::default(),
            run_ending_potion_centi: 50,
            replaced_potion_floor_centi: 50,
            alchemize_refill_centi: 900,
            potion_reward_credit: 9,
            potion_reward_chance: 0.40,
            potion_reward_elite_bonus: 0.125,
            death_save_premium_percent: 900,
            hp_value_table_centi: None,
            defeat_value_centi: None,
            internal_boss_adjustments: true,
            internal_boss_heuristics: None,
            generated_potion_credit: false,
            growth_centi_per_card_instance: BTreeMap::new(),
        }
    }
}

impl ResourcePricing {
    /// 某个开战药水栏的槽位价（整点，给了才有）。给了厘值时取它的整点近似：四舍五入，正数至少 1。
    #[inline]
    pub fn slot_cost(&self, slot: usize) -> Option<i32> {
        if let Some(c) = self.slot_cost_centi(slot) {
            return Some(if c > 0 { ((c + 50) / 100).max(1) } else { 0 });
        }
        self.potion_slot_cost.get(slot).copied().flatten().map(|c| c.clamp(0, i16::MAX as i32))
    }

    /// 某个开战药水栏的厘值槽位价（`potionSlotCostCenti` 给了这一栏才有）。
    #[inline]
    pub fn slot_cost_centi(&self, slot: usize) -> Option<i32> {
        self.potion_slot_cost_centi
            .get(slot)
            .copied()
            .flatten()
            .map(|c| c.clamp(0, i16::MAX as i32 * 100))
    }

    /// 是否给了任何厘值槽位价（给了时根基线打开药价的厘精度结算）。
    #[inline]
    pub fn has_centi_slot_costs(&self) -> bool {
        self.potion_slot_cost_centi.iter().any(Option::is_some)
    }

    /// 按房间类型的首领折算启发式是否打开（见 `internalBossHeuristics`）。
    #[inline]
    pub fn boss_heuristics_enabled(&self) -> bool {
        self.internal_boss_heuristics
            .unwrap_or(self.internal_boss_adjustments && self.hp_value_table_centi.is_none())
    }

    /// 在根上按本场的首领折算规则解出数值。`relief` 是解完 `MinimizeHpLoss` 之后的规则。
    pub fn resolve(&self, relief: BossHpRelief) -> ResolvedPricing {
        let mut hp = self.hp_centi_per_point;
        if self.internal_boss_adjustments {
            if let Some(v) = self.hp_centi_per_point_override {
                match relief {
                    BossHpRelief::None => hp.normal = v,
                    BossHpRelief::ActClearHeal => hp.act_clear = v,
                    BossHpRelief::RunEnding => hp.run_ending = v,
                }
            }
        } else {
            let v = self.hp_centi_per_point_override.unwrap_or(hp.normal);
            hp = HpWeightTable { normal: v, act_clear: v, run_ending: v };
        }
        if let Some(t) = &self.hp_value_table_centi {
            debug_assert!(validate_hp_table(t).is_ok());
        }
        ResolvedPricing {
            hp,
            hp_table: self.hp_value_table_centi.as_ref().map(|t| Arc::from(t.as_slice())),
            defeat_value_centi: self.defeat_value_centi,
            run_ending_potion_special: self.internal_boss_adjustments,
            boss_heuristics: self.boss_heuristics_enabled(),
            generated_potion: None,
            max_hp_gain_centi: self.max_hp_gain_centi,
            max_hp_loss_centi: self.max_hp_loss_centi,
            max_hp_counts_on_run_ending: self.max_hp_counts_on_run_ending || !self.internal_boss_adjustments,
            gold_centi_per_point: self.gold_centi_per_point,
            run_ending_potion_centi: self.run_ending_potion_centi,
            replaced_potion_floor_centi: self.replaced_potion_floor_centi,
            alchemize_refill_centi: self.alchemize_refill_centi,
            death_save_premium_percent: self.death_save_premium_percent,
        }
    }
}

/// 战斗中生成又留到终局的药水的计价上下文（`generatedPotionCredit` 打开时在根上建）。
#[derive(Clone, Debug, Eq, PartialEq)]
pub struct GeneratedPotionCredit {
    pub tiers: PotionTierCost,
    pub overrides: BTreeMap<PotionId, i32>,
    pub renewable_potion_shaped_rock: bool,
    pub initial_player_max_hp: i32,
    /// 最多计几瓶 = 开战时空栏数。
    pub cap: usize,
}

/// 战斗中金币变化的根上静态界（金币计价下保住现任解上界剪枝用）。
///
/// 内核里改金币的只有 `gold::gain_gold` 与 `gold::lose_gold`（读码确认，`sts2-kernel/src/commands/gold.rs`）。
/// 战斗中的调用者：
/// - 加：贪婪之手致命击杀非随从敌人（20 / 升级 25）、幸运鱼（每有一张牌进牌组 15）、巨口储蓄罐
///   （进房间 12）。加的数额先过 `ModifyGoldGained`：圆顶礼帽 ×1.25（每件一次）、外质 → 0。
///   贪婪之手没有 `CanBeGeneratedInCombat` 标记，战斗中的随机生成不会产生它；复制类效果只能复制场上已有的。
/// - 减：窃贼能力（地精佣兵开战时给自己上）、金印（回合开始付 3 金币换 1 能量）、诅咒「债务」（回合末在手 −10）。
#[derive(Clone, Copy, Debug, Default, Eq, PartialEq)]
pub struct GoldBound {
    /// 整场金币增量之和的上限（金币）。0 = 没有任何加金币的来源。
    pub gain_cap: i32,
    /// 是否有减金币的来源（偷窃、金印、债务）。
    pub may_decrease: bool,
}

impl GoldBound {
    /// 贪婪之手可计的致命击杀次数上限。敌人可能被召唤或分裂出来，击杀次数没有能静态算出的界，
    /// 取一个明显够大的值（单场正常不超过十个非随从敌人）。贪婪之手在场时成长证明本来就不成立，现任解剪枝已经关掉，
    /// 这个值实际上只用在「付费药能否改进」判据的松弛里（金币单价 > 0 且没有减金币来源时）。
    pub const HAND_OF_GREED_KILL_CAP: i64 = 30;
    /// 幸运鱼可计的「牌进牌组」次数上限（同样取明显够大的值；幸运鱼带成长标记，在场时剪枝本来就关）。
    pub const LUCKY_FYSH_CARD_CAP: i64 = 20;

    pub fn from_state(state: &sts2_kernel::state::BattleState) -> Self {
        use sts2_types::{MonsterId, PowerId};
        let relics: Vec<sts2_types::RelicId> =
            state.player.relics.iter().filter(|r| !r.is_melted).map(|r| r.id).collect();
        let cards: Vec<sts2_types::CardId> =
            state.cards.iter().filter(|c| !c.removed_from_state).map(|c| c.id).collect();
        let thief = state.creatures.iter().any(|cr| {
            cr.powers.iter().any(|p| p.id == PowerId::ThieveryPower)
                || (cr.monster_id == Some(MonsterId::GremlinMerc) && cr.is_alive())
        });
        Self::from_sources(&relics, &cards, thief)
    }

    /// `relics` = 未熔化的遗物，`cards` = 所有没移出局面的牌（含消耗堆，保守），`thief` = 有窃贼能力或活着的地精佣兵。
    pub fn from_sources(relics: &[sts2_types::RelicId], cards: &[sts2_types::CardId], thief: bool) -> Self {
        use sts2_types::{CardId, RelicId};
        let mut base: i64 = 0;
        let mut bowler = 0u32;
        let mut ectoplasm = false;
        let mut may_decrease = thief;
        for &r in relics {
            match r {
                RelicId::LuckyFysh => base += 15 * Self::LUCKY_FYSH_CARD_CAP,
                RelicId::MawBank => base += 12,
                RelicId::BowlerHat => bowler += 1,
                RelicId::Ectoplasm => ectoplasm = true,
                RelicId::SealOfGold => may_decrease = true,
                _ => {}
            }
        }
        if cards.contains(&CardId::HandOfGreed) {
            base += 25 * Self::HAND_OF_GREED_KILL_CAP;
        }
        if cards.contains(&CardId::Debt) {
            may_decrease = true;
        }
        let gain_cap = if ectoplasm || base == 0 {
            0
        } else {
            // 每件圆顶礼帽 ×1.25，内核按截断取整，向上取整的连乘是上界。
            let mut g = base;
            for _ in 0..bowler.min(16) {
                g = (g * 5 + 3) / 4;
            }
            g.min(i64::from(i32::MAX / 4)) as i32
        };
        Self { gain_cap, may_decrease }
    }

    /// 整场金币不会变（没有加也没有减的来源）。
    #[inline]
    pub const fn is_constant(&self) -> bool {
        self.gain_cap == 0 && !self.may_decrease
    }
}

/// 生成药水留存计价的上界松弛（整点生命）：开战时空栏数 × 任何药水可能的最高单瓶价值（≥ 0）。
/// 单瓶价值按 [`GeneratedPotionCredit`] 的计价规则：按种类覆盖（夹 0..=100）→ 三档 → 龙涎香 / 血药的特殊规则。
pub fn generated_potion_slack_hp(g: &GeneratedPotionCredit) -> i32 {
    let max_hp = g.initial_player_max_hp;
    let ambergris = g.tiers.high.max((max_hp.max(1) * 4 + 9) / 10);
    let blood = if max_hp <= 0 { g.tiers.normal } else { g.tiers.normal.max(max_hp * 20 / 100 + 1) };
    let overrides = g.overrides.values().map(|&c| c.clamp(0, 100)).max().unwrap_or(0);
    let best = g.tiers.normal.max(g.tiers.elevated).max(g.tiers.high).max(ambergris).max(blood).max(overrides).max(0);
    (best as i64 * g.cap as i64).min(i64::from(i32::MAX / 4)) as i32
}

/// 在根上解好的定价（`RootEvalBaseline::pricing`）。求解器的结算、节点分、上界、推演药价都从这里取。
#[derive(Clone, Debug, Eq, PartialEq)]
pub struct ResolvedPricing {
    /// 三档生命权重；`hpCentiPerPointOverride` 已经写进本场那一档（内部首领折算关掉时三档相同）。
    pub hp: HpWeightTable,
    /// 终局生命价值整表（给了就顶掉线性权重）。
    pub hp_table: Option<Arc<[i32]>>,
    /// 未胜路线的固定 V。
    pub defeat_value_centi: Option<i32>,
    /// 最终首领战付费药按 `run_ending_potion_centi` 计（= `internalBossAdjustments`）。
    pub run_ending_potion_special: bool,
    /// 节点分 / 遗物目标里按房间类型的首领折算启发式（`internalBossHeuristics` 解出）。
    pub boss_heuristics: bool,
    /// 生成药水留到终局的计价（`generatedPotionCredit` 打开时由根基线填）。
    pub generated_potion: Option<Arc<GeneratedPotionCredit>>,
    pub max_hp_gain_centi: i32,
    pub max_hp_loss_centi: i32,
    pub max_hp_counts_on_run_ending: bool,
    pub gold_centi_per_point: i32,
    pub run_ending_potion_centi: i32,
    pub replaced_potion_floor_centi: i32,
    pub alchemize_refill_centi: i32,
    pub death_save_premium_percent: i32,
}

impl Default for ResolvedPricing {
    fn default() -> Self {
        ResourcePricing::default().resolve(BossHpRelief::None)
    }
}

impl ResolvedPricing {
    /// 每点终局生命的权重（centi）。
    #[inline]
    pub const fn hp_scale(&self, relief: BossHpRelief) -> i32 {
        self.hp.get(relief)
    }

    /// 整表在 `hp` 处的值（越界按两端取）。
    #[inline]
    fn table_at(t: &[i32], hp: i32) -> i32 {
        t[(hp.max(0) as usize).min(t.len() - 1)]
    }

    /// 终局生命项（centi）：从 `initial_hp` 到 `end_hp` 的价值差。线性时 = (end − initial) × 权重
    /// （与收拢前同一个表达式），给了整表时 = 表[end] − 表[initial]。
    #[inline]
    pub fn hp_delta_value_centi(&self, end_hp: i32, initial_hp: i32, relief: BossHpRelief) -> i32 {
        match &self.hp_table {
            None => (end_hp - initial_hp).saturating_mul(self.hp_scale(relief)),
            Some(t) => Self::table_at(t, end_hp).saturating_sub(Self::table_at(t, initial_hp)),
        }
    }

    /// 终局生命 `hp` 的绝对价值（centi），评测口径「终局一侧」用：线性 = hp × 权重，整表 = 表[hp]。
    #[inline]
    pub fn hp_value_centi(&self, hp: i32, relief: BossHpRelief) -> i32 {
        match &self.hp_table {
            None => hp.saturating_mul(self.hp_scale(relief)),
            Some(t) => Self::table_at(t, hp),
        }
    }

    /// 这一档规则下是否计最大生命的增减。
    #[inline]
    pub const fn counts_max_hp(&self, relief: BossHpRelief) -> bool {
        !matches!(relief, BossHpRelief::RunEnding) || self.max_hp_counts_on_run_ending
    }

    /// 复活惩罚（整点生命）。
    #[inline]
    pub const fn death_save_premium(&self, death_save_hp_restored: i32) -> i32 {
        let r = if death_save_hp_restored > 0 { death_save_hp_restored } else { 0 };
        r * self.death_save_premium_percent / 100
    }

    /// 金币净变化 `gold_delta` 的价值，折成整点生命（四舍五入，远离零），并入长期生命差的「成长 / 目标加分」一项。
    /// 取整点是因为这一项和成长单价、遗物目标加分共用节点里的 16 位整点字段（转置支配比较也用它）。
    #[inline]
    pub fn gold_credit_hp(&self, gold_delta: i32) -> i32 {
        if self.gold_centi_per_point == 0 || gold_delta == 0 {
            return 0;
        }
        let centi = i64::from(gold_delta) * i64::from(self.gold_centi_per_point);
        let hp = if centi >= 0 { (centi + 50) / 100 } else { -((-centi + 50) / 100) };
        hp.clamp(i32::MIN as i64, i32::MAX as i64) as i32
    }

    /// 金币净变化的厘生命余数：精确值 `gold_delta × 单价` − `gold_credit_hp(gold_delta) × 100`，在 −50..=50。
    /// 终选与上界把它加回，得到按厘精确的金币当量；不计金币时 0。
    #[inline]
    pub fn gold_residual_centi(&self, gold_delta: i32) -> i32 {
        if self.gold_centi_per_point == 0 || gold_delta == 0 {
            return 0;
        }
        let exact = i64::from(gold_delta) * i64::from(self.gold_centi_per_point);
        (exact - i64::from(self.gold_credit_hp(gold_delta)) * 100) as i32
    }

    /// 现任解上界剪枝（`FrozenIncumbentBound`）在这套定价下是否仍然无损。
    ///
    /// 上界 =「从现在起不再掉血、不再回血、不再喝付费药」的 V，加上金币与生成药水留存两项的松弛
    /// （`RootEvalBaseline::pricing_credit_upper_bound_hp`），无损要求终局 V 对这几件事单调：
    /// 生命权重 ≥ 0（生命只降）、最大生命减少的代价 ≥ 0（最大生命只降）、药水的各项代价 ≥ 0
    /// （多喝一瓶机会成本不减），金币单价 ≥ 0（金币项的上界按「当前金币 + 根上静态增量上限」取，
    /// 单价为负时减金币反而加分，偷窃的数额没有静态界，保守关掉）。
    /// 最大生命增益的单价不影响：剪枝门槛（回血 / 成长证明）之内最大生命不会增加。
    /// 终局生命整表单调不减时，「之后不再掉血」仍给出上界（表[当前生命] ≥ 表[任何更低的终局生命]），可以照常剪。
    /// 生成药水留存的加分被「开战空栏数 × 最高单瓶价值」封顶，作为松弛并进上界，不再关剪枝。
    /// 不满足时剪枝整个关掉（不留会错剪的界）。
    #[inline]
    pub fn incumbent_bound_sound(&self) -> bool {
        self.hp.normal >= 0
            && self.hp.act_clear >= 0
            && self.hp.run_ending >= 0
            && self.hp_table.as_ref().is_none_or(|t| validate_hp_table(t).is_ok())
            && self.max_hp_loss_centi >= 0
            && self.run_ending_potion_centi >= 0
            && self.replaced_potion_floor_centi >= 0
            && self.gold_centi_per_point >= 0
    }

    /// 不带金币 / 生成药水松弛的旧判据（`is_pruned_by_certified_incumbent` 用：它比的是整点亏空，没有松弛项）。
    #[inline]
    pub fn incumbent_bound_sound_without_credit_slack(&self) -> bool {
        self.incumbent_bound_sound() && self.gold_centi_per_point == 0 && self.generated_potion.is_none()
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    /// 缺省值钉死为收拢前的常量（逐位不变的前提）。
    #[test]
    fn defaults_equal_former_constants() {
        let p = ResourcePricing::default();
        assert_eq!((p.hp_centi_per_point.normal, p.hp_centi_per_point.act_clear, p.hp_centi_per_point.run_ending), (100, 35, 20));
        assert_eq!(p.hp_centi_per_point_override, None);
        assert_eq!((p.max_hp_gain_centi, p.max_hp_loss_centi), (200, 100));
        assert!(!p.max_hp_counts_on_run_ending);
        assert_eq!(p.gold_centi_per_point, 0);
        assert!(p.potion_slot_cost.is_empty());
        assert_eq!((p.potion_tier_cost.normal, p.potion_tier_cost.elevated, p.potion_tier_cost.high), (9, 14, 18));
        // 原来 elevated 由 (9 × 3 + 1) / 2 推出、high 由 9 × 2 推出
        assert_eq!(p.potion_tier_cost.elevated, (9 * 3 + 1) / 2);
        assert_eq!(p.potion_tier_cost.high, 9 * 2);
        assert_eq!((p.run_ending_potion_centi, p.replaced_potion_floor_centi, p.alchemize_refill_centi), (50, 50, 900));
        assert_eq!(p.potion_reward_credit, 9);
        assert_eq!(p.potion_reward_chance.to_bits(), 0.40f32.to_bits());
        assert_eq!(p.potion_reward_elite_bonus.to_bits(), 0.125f32.to_bits());
        assert_eq!(p.death_save_premium_percent, 900);
        assert!(p.hp_value_table_centi.is_none() && p.defeat_value_centi.is_none());
        assert!(p.internal_boss_adjustments && !p.generated_potion_credit);
        assert!(p.internal_boss_heuristics.is_none() && p.boss_heuristics_enabled());
        assert!(p.growth_centi_per_card_instance.is_empty());
        let r = ResolvedPricing::default();
        assert_eq!(r.hp_scale(BossHpRelief::None), 100);
        assert_eq!(r.hp_scale(BossHpRelief::ActClearHeal), 35);
        assert_eq!(r.hp_scale(BossHpRelief::RunEnding), 20);
        assert!(r.counts_max_hp(BossHpRelief::None) && !r.counts_max_hp(BossHpRelief::RunEnding));
        assert_eq!(r.death_save_premium(7), 63);
        assert_eq!(r.gold_credit_hp(123), 0);
        assert!(r.incumbent_bound_sound());
    }

    #[test]
    fn empty_object_deserializes_to_defaults_and_partial_overrides() {
        let p: ResourcePricing = serde_json::from_str("{}").unwrap();
        assert_eq!(p, ResourcePricing::default());
        let p: ResourcePricing =
            serde_json::from_str(r#"{"hpCentiPerPoint":{"actClear":50},"goldCentiPerPoint":15,"potionSlotCost":[null,25]}"#).unwrap();
        assert_eq!(p.hp_centi_per_point, HpWeightTable { normal: 100, act_clear: 50, run_ending: 20 });
        assert_eq!(p.slot_cost(0), None);
        assert_eq!(p.slot_cost(1), Some(25));
        assert_eq!(p.slot_cost(9), None);
        assert!(serde_json::from_str::<ResourcePricing>(r#"{"goldPrice":1}"#).is_err());
    }

    #[test]
    fn override_replaces_only_this_combat_tier_and_gold_rounds() {
        let p = ResourcePricing { hp_centi_per_point_override: Some(60), gold_centi_per_point: 15, ..Default::default() };
        let r = p.resolve(BossHpRelief::ActClearHeal);
        assert_eq!((r.hp.normal, r.hp.act_clear, r.hp.run_ending), (100, 60, 20));
        assert_eq!(r.gold_credit_hp(20), 3);
        assert_eq!(r.gold_credit_hp(15), 2);
        assert_eq!(r.gold_credit_hp(10), 2); // 1.5 → 2（远离零）
        assert_eq!(r.gold_credit_hp(-10), -2);
        // 金币单价 ≥ 0 时上界剪枝不再关（金币项另加松弛）；单价 < 0 仍关
        assert!(r.incumbent_bound_sound());
        assert!(!r.incumbent_bound_sound_without_credit_slack());
        let neg_gold = ResourcePricing { gold_centi_per_point: -5, ..Default::default() }.resolve(BossHpRelief::None);
        assert!(!neg_gold.incumbent_bound_sound());
        let neg = ResourcePricing { max_hp_loss_centi: -1, ..Default::default() }.resolve(BossHpRelief::None);
        assert!(!neg.incumbent_bound_sound());
        let big = ResourcePricing { max_hp_gain_centi: 5000, hp_centi_per_point_override: Some(400), ..Default::default() }
            .resolve(BossHpRelief::None);
        assert!(big.incumbent_bound_sound());
    }

    /// 金币增量上限：没有加金币的来源时 0（金币只会减或不变，松弛为 0）；有来源时为正，圆顶礼帽放大、外质清零。
    #[test]
    fn gold_bound_zero_without_sources_positive_with_sources() {
        use sts2_types::{CardId, RelicId};
        let none = GoldBound::from_sources(&[RelicId::BurningBlood], &[CardId::StrikeIronclad], false);
        assert_eq!(none, GoldBound { gain_cap: 0, may_decrease: false });
        assert!(none.is_constant());
        // 只有偷窃：增量上限仍为 0，但金币会变
        let thief = GoldBound::from_sources(&[], &[CardId::StrikeIronclad], true);
        assert_eq!((thief.gain_cap, thief.may_decrease, thief.is_constant()), (0, true, false));
        let seal = GoldBound::from_sources(&[RelicId::SealOfGold], &[], false);
        assert!(seal.may_decrease && seal.gain_cap == 0);
        let greed = GoldBound::from_sources(&[], &[CardId::HandOfGreed], false);
        assert_eq!(greed.gain_cap, 25 * 30);
        assert!(!greed.may_decrease);
        let maw = GoldBound::from_sources(&[RelicId::MawBank, RelicId::BowlerHat], &[], false);
        assert_eq!(maw.gain_cap, 15); // ⌈12 × 1.25⌉
        let ecto = GoldBound::from_sources(&[RelicId::MawBank, RelicId::Ectoplasm], &[CardId::HandOfGreed], false);
        assert_eq!(ecto.gain_cap, 0);
    }
}
