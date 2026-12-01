//! 终局结果：求解后在进程内从同一个根状态把动作序列走一遍，取终局生命与药水栏。
//!
//! 两个口径（批跑结果里都输出，字段名分开）：
//!
//! **v1**（与 `tools/reference.py` 的 `metric()` 一致，要改两边一起改）：
//! - 终局生命：打赢时为战斗结束瞬间玩家的当前生命；没打赢记 0。
//! - 用药瓶数：max(UsePotion 条数, 开战与终局药水栏的净减少数)。
//! - 折算终局生命：打赢时 = 终局生命 − [`POTION_HP_COST`] × 用药瓶数；
//!   没打赢 = −[`POTION_HP_COST`] × 开战时持有的药水瓶数。
//!
//! **v2**（[`METRIC_VERSION`]，见 [`MetricV2`]）：终局生命 + 终局药水栏价值 − 开战药水栏价值，
//! 每瓶药的价值取内核自己的计价函数（`PotionValuationRegistry::strategic_hp_cost_for_root`，
//! 按该根的最大生命、遗物、玩家阈值覆盖取值）。三处可选开关见 [`V2Options`]，默认
//! [`V2Options::ALIGNED`] 取与求解器整场结算（`V = 长期生命差 − 药水机会成本`）最接近的做法；
//! [`V2Options::LITERAL`] 是不带任何求解器修正的字面定义。数值以百分之一点生命（centi）存整数。
//! 默认口径里所有「资源折分」的数（生命权重、最大生命单价、终局首领药价、补给抵扣、金币单价）都取自
//! 求解器同一份定价（策略键 `pricing`，冻结在根基线 `RootEvalBaseline::pricing`），没有自己的副本。
//!
//! 进程内回放不经过导出/导入，根状态上的待选项（`pending`）原样保留，开局带待选项的根也能走通。

use serde::{Deserialize, Serialize};
use smallvec::SmallVec;
use sts2_content::Sts2Content;
use sts2_kernel::{BattleState, CardHandle, CombatEngine, CreatureHandle, KernelError, StepOutcome};
use sts2_search::eval::{
    evaluate_fast, generated_potion_credit_hp, ActEndingBossPolicy, BossHpRelief, PotionUsePolicy, PotionValuationRegistry, RootEvalBaseline,
};
use sts2_search::pricing::{HpWeightTable, ResolvedPricing};
use sts2_search::{PlannedAction, SearchPolicy};
use sts2_types::PotionId;

/// v1：每多用一瓶药折算的生命（上游社区口径）。Rust 侧唯一的定义处。
pub const POTION_HP_COST: i32 = 9;

/// 现行默认口径的版本号（v1 = 每瓶 9 点；v2 = 按内核计价的药水栏价值差）。
pub const METRIC_VERSION: u32 = 2;

/// 返回 (终局生命, 折算终局生命)。
pub fn metric(won: bool, final_hp: i32, potions_used: i32, potions_held_at_start: i32) -> (i32, i32) {
    if won {
        (final_hp, final_hp - POTION_HP_COST * potions_used)
    } else {
        (0, -POTION_HP_COST * potions_held_at_start)
    }
}

/// 写进批跑结果的终局字段（旧结果没有这些字段，读进来是 `None`）。
#[derive(Clone, Debug, PartialEq, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct FinalOutcome {
    /// 指标用的胜负：回放得到的胜负（回放走不通时退回搜索声称的胜负）。
    pub metric_won: bool,
    pub final_hp: i32,
    pub potions_used: i32,
    pub potions_held_at_start: i32,
    pub adjusted_final_hp: i32,
    /// `replay` = 进程内回放实测；`lowerBoundFromHpLost` = 回放走不通，终局生命用
    /// max(开战生命 − hpLost, 1) 作下界、用药只数 UsePotion 条数（与 reference.py 相同）。
    pub final_hp_source: String,
    pub replay: ReplayInfo,
    /// v2 口径与求解器视角的诊断量。旧结果没有，读进来是 `None`。
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub metric_v2: Option<MetricV2>,
}

/// v2 口径的三处可选开关（都是相对字面定义「终局生命 + 终局药水价值 − 开战药水价值」的修正）。
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub struct V2Options {
    /// 生命按求解器的每点权重计（定价 `pricing.hpCentiPerPoint`：缺省普通 100、幕末首领 35、终局首领 20），
    /// 终局首领的药水按 `pricing.runEndingPotionCenti`（缺省每瓶 0.5 点）计。关掉时生命 1:1。
    pub boss_relief: bool,
    /// 战斗中生成、终局仍在栏里的药水也计价值（求解器不计：生成的药喝掉是免费的，留着也不加分）。
    pub generated_credit: bool,
    /// 扣掉求解器的补给抵扣：开战药水栏满且预计有药水掉落时第一瓶的抵扣、炼制（Alchemize）补回
    /// （`compute_net_potion_opportunity_cost_centi` 里的 replacement 部分）。
    pub replacement_credit: bool,
    /// 最大生命的增减按求解器的单价折成生命（`pricing.maxHpGainCenti` / `maxHpLossCenti`，缺省 +2 / −1 点；
    /// 终局首领与「不考虑局外收益」时按求解器规则不计增益）。
    pub max_hp_credit: bool,
    /// 终局生命加上战后遗物回血（燃烧之血等无条件回血，封顶到最大生命；`ranked_post_combat_relic_heal`）。
    pub relic_heal: bool,
    /// 定价里的其余几项照求解器计：金币净变化（`pricing.goldCentiPerPoint`，缺省 0 = 不计；与求解器一样取整到整点）、
    /// 生成药水留存（`pricing.generatedPotionCredit`，缺省关）、未胜的固定价值（`pricing.defeatValueCenti`，缺省不给）。
    pub pricing_extras: bool,
}

impl V2Options {
    /// 默认：与求解器整场结算最接近。
    pub const ALIGNED: Self =
        Self { boss_relief: true, generated_credit: false, replacement_credit: true, max_hp_credit: true, relic_heal: true, pricing_extras: true };
    /// 字面定义：生命 1:1、生成的药留着也算、不扣补给抵扣、不计最大生命与战后回血。
    pub const LITERAL: Self =
        Self { boss_relief: false, generated_credit: true, replacement_credit: false, max_hp_credit: false, relic_heal: false, pricing_extras: false };
}

/// v2 口径的结果（centi = 百分之一点生命）。
#[derive(Clone, Debug, PartialEq, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct MetricV2 {
    pub version: u32,
    /// 默认口径（[`V2Options::ALIGNED`]）。
    pub adjusted_centi: i64,
    /// 字面口径（[`V2Options::LITERAL`]）。
    pub literal_centi: i64,
    /// 开战时药水栏各瓶的价值之和（点生命，按内核计价；含瓶装妖精）。
    pub potion_value_start: i32,
    /// 终局时药水栏各瓶的价值之和（含战斗中生成的；没打赢记 0）。
    pub potion_value_end: i32,
    /// 开战持有、终局已不在（喝掉、自动触发或被替换）的瓶数及其价值之和。
    pub root_potions_consumed: i32,
    pub root_value_consumed: i32,
    /// 默认口径下的生命缩放（百分比，非首领 100）。
    pub hp_scale_percent: i32,
    pub max_hp_start: i32,
    pub max_hp_end: i32,
    /// 金币净变化（终局 − 开战；没打赢记 0）。只在金币计价时输出。
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub gold_delta: Option<i32>,
    /// 求解器视角（同一路线、同一根，内核函数重算）：长期生命差、药水机会成本、
    /// 二者之差 V（求解器最终选路线时的主排序量，胜负等硬条件之后）。
    pub solver_persistent_centi: i64,
    pub solver_potion_cost_centi: i64,
    pub solver_objective_centi: i64,
}

/// 质量对比 / 参照用哪个口径。
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum MetricKind {
    V1,
    /// v2 默认口径（[`V2Options::ALIGNED`]）。
    V2,
    /// v2 字面口径（[`V2Options::LITERAL`]）。
    V2Literal,
}

impl MetricKind {
    pub fn parse(s: &str) -> Result<Self, String> {
        match s {
            "v1" => Ok(Self::V1),
            "v2" => Ok(Self::V2),
            "v2-literal" => Ok(Self::V2Literal),
            other => Err(format!("不认识的口径 {other}（可选 v1 / v2 / v2-literal）")),
        }
    }

    pub fn name(self) -> &'static str {
        match self {
            Self::V1 => "v1",
            Self::V2 => "v2",
            Self::V2Literal => "v2-literal",
        }
    }

    /// 该口径下的折算终局生命（centi）；结果里没有对应字段（旧格式）时为 None。
    pub fn centi(self, f: &FinalOutcome) -> Option<i64> {
        match self {
            Self::V1 => Some(i64::from(f.adjusted_final_hp) * 100),
            Self::V2 => f.metric_v2.as_ref().map(|m| m.adjusted_centi),
            Self::V2Literal => f.metric_v2.as_ref().map(|m| m.literal_centi),
        }
    }
}

/// centi → 点生命的文字（整数不带小数，否则两位小数）。
pub fn fmt_centi(c: i64) -> String {
    if c % 100 == 0 {
        (c / 100).to_string()
    } else {
        format!("{:.2}", c as f64 / 100.0)
    }
}

/// 终局药水栏与胜负（计 v2 用）。
#[derive(Clone, Debug)]
pub struct EndBelt {
    pub won: bool,
    pub final_hp: i32,
    pub slots: Vec<Option<PotionId>>,
    pub generated_mask: u16,
    /// 本场炼制（Alchemize）次数（终局 − 开战）。
    pub alchemize_count: i32,
    pub max_hp: i32,
    /// 金币净变化（终局 − 开战）。
    pub gold_delta: i32,
}

/// 计 v2 用的策略：只取影响药水计价与首领缩放的字段，其它（束宽、按栏位指令……）一律默认，
/// 这样同一根在不同搜索配置下的 v2 可比。
pub fn metric_policy(run: &SearchPolicy) -> SearchPolicy {
    SearchPolicy {
        potion_hp_threshold_overrides: run.potion_hp_threshold_overrides.clone(),
        predict_potion_reward: run.predict_potion_reward,
        potion_reward_replacement_hp_credit: run.potion_reward_replacement_hp_credit,
        act_transition_boss_hp_strategy: run.act_transition_boss_hp_strategy,
        final_boss_hp_strategy: run.final_boss_hp_strategy,
        is_non_final_act3_boss: run.is_non_final_act3_boss,
        ignore_long_term_rewards: run.ignore_long_term_rewards,
        pricing: run.pricing.clone(),
        ..SearchPolicy::default()
    }
}

/// 计 v2 的上下文：按 [`metric_policy`] 建的根基线与玩家阈值覆盖。
#[derive(Clone, Debug)]
pub struct MetricCtx {
    pub base: RootEvalBaseline,
    pub overrides: std::collections::BTreeMap<PotionId, i32>,
    /// 药水按种类的三档价值（定价 `pricing.potionTierCost`），给战斗中生成的药计价用。
    pub tiers: sts2_search::pricing::PotionTierCost,
}

impl MetricCtx {
    pub fn new(root: &BattleState, run_policy: &SearchPolicy) -> Self {
        let mp = metric_policy(run_policy);
        let base = RootEvalBaseline::from_state_with_policy(root, &Sts2Content, &mp);
        Self { base, overrides: mp.potion_hp_threshold_overrides, tiers: mp.pricing.potion_tier_cost }
    }
}

/// 开战药水栏：(栏位, 药水, 价值)。价值 = 根基线里冻结的每栏代价（内核 `strategic_hp_cost_for_root`）。
pub fn root_potions(root: &BattleState, base: &RootEvalBaseline) -> Vec<(usize, PotionId, i32)> {
    root.player
        .potion_slots
        .iter()
        .enumerate()
        .take(16)
        .filter_map(|(i, s)| s.map(|p| (i, p, i32::from(base.root_slot_costs[i].max(0)))))
        .collect()
}

/// 某个开战药水在终局时是否已不在原栏（喝掉、自动触发，或栏位被战斗中生成的药占了）。
fn consumed(slot: usize, pid: PotionId, end: &EndBelt) -> bool {
    let generated = slot < 16 && end.generated_mask & (1u16 << slot) != 0;
    generated || end.slots.get(slot).copied().flatten() != Some(pid)
}

/// v2（centi）。没打赢按「生命归零、开战药水全丢、不给补给抵扣」计。
pub fn metric_v2_centi(root: &BattleState, ctx: &MetricCtx, end: &EndBelt, opts: V2Options) -> i64 {
    let base = &ctx.base;
    let pots = root_potions(root, base);
    let mut b = base.clone();
    if !opts.replacement_credit || !end.won {
        b.base_replacement_credit_centi = 0;
    }
    if !opts.boss_relief {
        b.encounter_boss_hp_relief = BossHpRelief::None;
        // 字面口径：生命 1:1（不用定价里的权重）。
        b.pricing = ResolvedPricing { hp: HpWeightTable::default(), hp_table: None, ..b.pricing };
    }
    // 付费药按厘累计（`root_slot_costs_centi`：厘精度药价给了的栏用厘值，其余 = 整点 × 100，与原来的整点累计 × 100 相同）
    let mut paid_cost_centi = 0i32;
    let mut paid_count = 0i32;
    let mut fairy_cost = 0i32;
    for &(slot, pid, v) in &pots {
        if end.won && !consumed(slot, pid, end) {
            continue;
        }
        if pid == PotionId::FairyInABottle {
            // 自动触发，不是求解器的「可选付费药水」；按价值直接扣（求解器另用复活惩罚）。
            fairy_cost += v;
        } else if v > 0 {
            paid_cost_centi += base.root_slot_costs_centi[slot];
            paid_count += 1;
        }
    }
    let alch = if opts.replacement_credit && end.won { end.alchemize_count.max(0) } else { 0 };
    let empty = if end.won {
        end.slots.iter().take(16).filter(|s| s.is_none()).count() as i32
    } else {
        root.player.potion_slots.len().min(16) as i32
    };
    let mut fairy_centi = i64::from(fairy_cost) * 100;
    if opts.boss_relief
        && b.encounter_boss_hp_relief == BossHpRelief::RunEnding
        && b.pricing.run_ending_potion_special
        && fairy_cost > 0
    {
        fairy_centi = i64::from(b.pricing.run_ending_potion_centi);
    }
    let potion_cost =
        i64::from(PotionUsePolicy::compute_net_potion_opportunity_cost_from_raw_centi(paid_cost_centi, paid_count, alch, empty, &b));
    let relief = if opts.boss_relief { base.boss_hp_relief } else { BossHpRelief::None };
    let hp_centi = if end.won {
        let end_max = if opts.max_hp_credit { end.max_hp } else { base.initial_player_max_hp };
        let heal = if opts.relic_heal {
            ActEndingBossPolicy::ranked_post_combat_relic_heal(base.post_combat_relic_heal, true, end.final_hp, end.max_hp)
        } else {
            0
        };
        // 内核的长期生命差（不含复活、成长奖励；金币计价时含金币）再加回开战生命 × 缩放，得到「终局一侧」的生命当量。
        let gold_hp = if opts.pricing_extras {
            b.pricing.gold_credit_hp(end.gold_delta)
                + generated_potion_credit_hp(&end.slots, end.generated_mask, &b.pricing)
        } else {
            0
        };
        let delta = ActEndingBossPolicy::compute_net_persistent_hp_delta_centi(
            end.final_hp,
            heal,
            base.initial_player_hp,
            end_max,
            base.initial_player_max_hp,
            0,
            gold_hp,
            relief,
            base.ignore_long_term_rewards,
            0,
            &b.pricing,
        );
        // 金币按厘精确（整点之外的余数）
        let gold_residual = if opts.pricing_extras { b.pricing.gold_residual_centi(end.gold_delta) } else { 0 };
        i64::from(delta) + i64::from(gold_residual) + i64::from(b.pricing.hp_value_centi(base.initial_player_hp, relief))
    } else {
        0
    };
    if !end.won && opts.pricing_extras {
        if let Some(d) = b.pricing.defeat_value_centi {
            // 求解器的未胜 V 是固定值（相对开战）；换到「终局一侧」再加回开战生命的价值。
            return i64::from(d) + i64::from(b.pricing.hp_value_centi(base.initial_player_hp, relief));
        }
    }
    let mut gen_centi = 0i64;
    if opts.generated_credit && end.won {
        for (slot, s) in end.slots.iter().enumerate().take(16) {
            if let Some(pid) = s {
                if end.generated_mask & (1u16 << slot) != 0 {
                    let v = PotionValuationRegistry::strategic_hp_cost_for_root(
                        *pid,
                        base.renewable_potion_shaped_rock,
                        base.initial_player_max_hp,
                        &ctx.overrides,
                        &ctx.tiers,
                    );
                    gen_centi += i64::from(v) * 100;
                }
            }
        }
    }
    hp_centi + gen_centi - potion_cost - fairy_centi
}

/// 求解器视角：同一根、同一路线，用内核函数重算 (长期生命差, 药水机会成本)（centi）。
/// 「付费药水」= 开战持有、终局已不在原栏、不是瓶装妖精、代价大于 0 的（与搜索里按根冻结的每栏代价
/// 累计 `optional_paid_potion_cost` 的规则相同；本工具的策略没有按栏位指令）。
fn solver_view(root: &BattleState, state: &BattleState, base: &RootEvalBaseline, end: &EndBelt) -> (i64, i64) {
    if !end.won {
        if let Some(d) = base.pricing.defeat_value_centi {
            return (i64::from(d), 0);
        }
    }
    let f = evaluate_fast(state, &Sts2Content, base, None);
    let max_hp = if f.player_max_hp > 0 { f.player_max_hp } else { base.initial_player_max_hp.max(1) };
    let heal = ActEndingBossPolicy::ranked_post_combat_relic_heal(base.post_combat_relic_heal, end.won, f.player_hp, max_hp);
    let persistent = ActEndingBossPolicy::compute_net_persistent_hp_delta_centi(
        f.player_hp,
        heal,
        base.initial_player_hp,
        max_hp,
        base.initial_player_max_hp,
        f.death_save_hp_restored,
        f.strategic_hp_credit,
        base.boss_hp_relief,
        base.ignore_long_term_rewards,
        i32::from(f.feed_count) * base.feed_max_hp_per_kill,
        &base.pricing,
    );
    let persistent = persistent.saturating_add(f.pricing_residual_centi);
    let mut paid_cost_centi = 0;
    let mut paid_count = 0;
    for (slot, pid, v) in root_potions(root, base) {
        if pid != PotionId::FairyInABottle && v > 0 && consumed(slot, pid, end) {
            paid_cost_centi += base.root_slot_costs_centi[slot];
            paid_count += 1;
        }
    }
    let cost = PotionUsePolicy::compute_net_potion_opportunity_cost_from_raw_centi(
        paid_cost_centi,
        paid_count,
        i32::from(f.alchemize_count),
        i32::from(f.empty_potion_slots),
        base,
    );
    (i64::from(persistent), i64::from(cost))
}

fn base_max(s: &BattleState) -> i32 {
    s.player_creature().map_or(s.player.max_hp, |c| c.max_hp)
}

/// 由终局状态算 v2 全套字段。`state` 为 None（回放走不通）时按动作里的 UsePotion 栏位推定终局药水栏。
pub fn compute_v2(
    root: &BattleState,
    ctx: &MetricCtx,
    state: Option<&BattleState>,
    won: bool,
    final_hp: i32,
    actions: &[PlannedAction],
) -> MetricV2 {
    let end = match state {
        Some(s) => EndBelt {
            won,
            final_hp,
            slots: s.player.potion_slots.to_vec(),
            generated_mask: s.player.combat_generated_potion_mask,
            alchemize_count: s.semantic_history.growth_rewards.alchemize - root.semantic_history.growth_rewards.alchemize,
            max_hp: s.player_creature().map_or(s.player.max_hp, |c| c.max_hp),
            gold_delta: if won { s.player.gold - root.player.gold } else { 0 },
        },
        None => {
            let mut slots = root.player.potion_slots.to_vec();
            for a in actions {
                if let PlannedAction::UsePotion { potion_slot, .. } = a {
                    if let Some(s) = slots.get_mut(*potion_slot) {
                        *s = None;
                    }
                }
            }
            EndBelt { won, final_hp, slots, generated_mask: 0, alchemize_count: 0, max_hp: base_max(root), gold_delta: 0 }
        }
    };
    let base = &ctx.base;
    let pots = root_potions(root, base);
    let start_value: i32 = pots.iter().map(|p| p.2).sum();
    let (consumed_n, consumed_v) = pots
        .iter()
        .filter(|&&(slot, pid, _)| !won || consumed(slot, pid, &end))
        .fold((0, 0), |(n, v), p| (n + 1, v + p.2));
    let end_value: i32 = if won {
        end.slots
            .iter()
            .enumerate()
            .take(16)
            .filter_map(|(slot, s)| {
                s.map(|pid| match pots.iter().find(|p| p.0 == slot && p.1 == pid) {
                    Some(p) if end.generated_mask & (1u16 << slot) == 0 => p.2,
                    _ => PotionValuationRegistry::strategic_hp_cost_for_root(
                        pid,
                        base.renewable_potion_shaped_rock,
                        base.initial_player_max_hp,
                        &ctx.overrides,
                        &ctx.tiers,
                    ),
                })
            })
            .sum()
    } else {
        0
    };
    let (sp, sc) = match state {
        Some(s) => solver_view(root, s, base, &end),
        None => (0, 0),
    };
    MetricV2 {
        version: METRIC_VERSION,
        adjusted_centi: metric_v2_centi(root, ctx, &end, V2Options::ALIGNED),
        literal_centi: metric_v2_centi(root, ctx, &end, V2Options::LITERAL),
        potion_value_start: start_value,
        potion_value_end: end_value,
        root_potions_consumed: consumed_n,
        root_value_consumed: consumed_v,
        hp_scale_percent: base.pricing.hp_scale(base.boss_hp_relief),
        max_hp_start: base_max(root),
        max_hp_end: end.max_hp,
        gold_delta: (base.pricing.gold_centi_per_point != 0).then_some(end.gold_delta),
        solver_persistent_centi: sp,
        solver_potion_cost_centi: sc,
        solver_objective_centi: sp - sc,
    }
}

#[derive(Clone, Debug, PartialEq, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct ReplayInfo {
    /// 走通、恰好在最后一个动作结束（或停在非终局）、且与搜索声称一致。
    pub ok: bool,
    /// 回放结局与搜索声称（胜负、打赢时的 hpLost）一致。
    pub matches_search: bool,
    /// `CombatEnded` / `Ok`（动作走完、战斗未结束）/ `NeedsChoice` / `Error`。
    pub outcome: String,
    pub use_potion_actions: i32,
    pub potion_slots_consumed: i32,
    pub hp_lost: i32,
    #[serde(default, skip_serializing_if = "Vec::is_empty")]
    pub issues: Vec<String>,
}

fn filled_slots(state: &BattleState) -> i32 {
    state.player.potion_slots.iter().filter(|s| s.is_some()).count() as i32
}

fn run_with_choices<F>(
    state: &mut BattleState,
    choices: &Option<Vec<Vec<usize>>>,
    first: F,
) -> Result<StepOutcome, KernelError>
where
    F: FnOnce(&mut BattleState, &mut SmallVec<[Vec<usize>; 2]>) -> Result<StepOutcome, KernelError>,
{
    // 与 sts2-ffi 的 step 相同：先执行动作（内核从队列里取能用的选择），剩下的逐个 resume。
    let mut q: SmallVec<[Vec<usize>; 2]> = choices.clone().unwrap_or_default().into_iter().collect();
    let mut outcome = first(state, &mut q)?;
    while matches!(outcome, StepOutcome::NeedsChoice(_)) && !q.is_empty() {
        let sel = q.remove(0);
        outcome = CombatEngine::resume_choice(state, &Sts2Content, &sel)?;
    }
    Ok(outcome)
}

/// 在进程内执行一个规划动作（动作内嵌的 choices 依次喂给待决选择）。
pub fn apply(state: &mut BattleState, a: &PlannedAction) -> Result<StepOutcome, KernelError> {
    let c = &Sts2Content;
    let target = |t: &Option<i32>| t.map(|h| CreatureHandle(h as u32));
    match a {
        PlannedAction::TurnSetup { choices } => {
            let mut outcome = StepOutcome::Completed;
            for sel in choices.iter().flatten() {
                outcome = CombatEngine::resume_choice(state, c, sel)?;
            }
            Ok(outcome)
        }
        PlannedAction::PlayCard { card_handle, target_handle, choices } => run_with_choices(state, choices, |s, q| {
            CombatEngine::play_card(s, c, CardHandle(*card_handle as u32), target(target_handle), q)
        }),
        PlannedAction::UsePotion { potion_slot, target_handle, choices, .. } => {
            run_with_choices(state, choices, |s, q| CombatEngine::use_potion(s, c, *potion_slot, target(target_handle), q))
        }
        PlannedAction::EndTurn { choices } => run_with_choices(state, choices, |s, _| CombatEngine::end_player_turn(s, c)),
    }
}

/// 结果里最终报告的掉血（`RootOutcome.hp_lost`）再与回放核对一次：打赢时两者必须相等，
/// 否则把 `matchesSearch` / `ok` 置假并写明。`evaluate` 核对的是传进去的声称值，
/// 调用方若在传入前后做了换算（以前 bench 就是先减根累计再核对、报告时又加回去），
/// 只核对传入值会漏掉报告值与回放的不一致。
pub fn check_reported_hp_lost(fo: &mut FinalOutcome, reported_won: bool, reported_hp_lost: i32) {
    let r = &mut fo.replay;
    if reported_won && fo.metric_won && r.outcome == "CombatEnded" && reported_hp_lost != r.hp_lost {
        r.matches_search = false;
        r.ok = false;
        r.issues.push(format!("报告的 hpLost {reported_hp_lost} 与回放累计掉血 {} 不一致", r.hp_lost));
    }
}

/// 从 `root`（求解用的同一个根）回放 `actions`，与搜索声称的 `claimed_won` / `claimed_hp_lost` 核对。
/// 两者都按「从 `root` 起掉的血」（终局累计掉血减根的累计掉血）计，与 `SearchStatistics.hp_lost` 同一口径。
pub fn evaluate(
    root: &BattleState,
    actions: &[PlannedAction],
    claimed_won: bool,
    claimed_hp_lost: i32,
    policy: &SearchPolicy,
) -> FinalOutcome {
    evaluate_with(root, &MetricCtx::new(root, policy), actions, claimed_won, claimed_hp_lost)
}

/// 同 [`evaluate`]，复用已建好的 [`MetricCtx`]（同一根反复回放时省掉重建根基线）。
pub fn evaluate_with(
    root: &BattleState,
    ctx: &MetricCtx,
    actions: &[PlannedAction],
    claimed_won: bool,
    claimed_hp_lost: i32,
) -> FinalOutcome {
    let start_potions = filled_slots(root);
    let start_hp = root.player.current_hp;
    let use_potion_actions = actions.iter().filter(|a| matches!(a, PlannedAction::UsePotion { .. })).count() as i32;
    let mut state = root.clone();
    let mut issues = Vec::new();
    let mut last = StepOutcome::Completed;
    let mut failed = false;
    for (i, a) in actions.iter().enumerate() {
        match apply(&mut state, a) {
            Ok(o) => last = o,
            Err(e) => {
                issues.push(format!("第 {} 步回放失败: {e}", i + 1));
                failed = true;
                break;
            }
        }
        if matches!(last, StepOutcome::CombatEnded { .. }) && i + 1 < actions.len() {
            issues.push(format!("战斗在第 {} 步就结束了，后面 {} 个动作被忽略", i + 1, actions.len() - i - 1));
            break;
        }
        if matches!(last, StepOutcome::NeedsChoice(_)) {
            issues.push(format!("第 {} 步后停在待决选择上（动作里的 choices 不够用）", i + 1));
            break;
        }
    }
    let replay_won = !failed && matches!(last, StepOutcome::CombatEnded { won: true });
    let outcome = if failed {
        "Error"
    } else {
        match last {
            StepOutcome::Completed => "Ok",
            StepOutcome::NeedsChoice(_) => "NeedsChoice",
            StepOutcome::CombatEnded { .. } => "CombatEnded",
        }
    };
    let hp_lost = state.player.cumulative_hp_lost - root.player.cumulative_hp_lost;
    let consumed = start_potions - filled_slots(&state);
    let mut matches_search = replay_won == claimed_won;
    if !matches_search {
        issues.push(format!(
            "胜负不一致: 搜索 {}，回放 {outcome}{}",
            if claimed_won { "胜" } else { "负" },
            if replay_won { "/胜" } else { "" }
        ));
    }
    if claimed_won && replay_won && hp_lost != claimed_hp_lost {
        matches_search = false;
        issues.push(format!("hpLost 不一致: 搜索 {claimed_hp_lost}，回放累计掉血 {hp_lost}"));
    }
    let replay = ReplayInfo {
        ok: issues.is_empty(),
        matches_search,
        outcome: outcome.to_owned(),
        use_potion_actions,
        potion_slots_consumed: consumed,
        hp_lost,
        issues,
    };
    if failed {
        // 与 reference.py 回放走不通时的退路相同。
        let won = claimed_won;
        let (final_hp, adj) = metric(won, (start_hp - claimed_hp_lost).max(1), use_potion_actions, start_potions);
        let v2 = compute_v2(root, ctx, None, won, final_hp, actions);
        return FinalOutcome {
            metric_won: won,
            final_hp,
            potions_used: use_potion_actions,
            potions_held_at_start: start_potions,
            adjusted_final_hp: adj,
            final_hp_source: "lowerBoundFromHpLost".to_owned(),
            replay,
            metric_v2: Some(v2),
        };
    }
    let potions_used = use_potion_actions.max(consumed);
    let (final_hp, adj) = metric(replay_won, state.player.current_hp, potions_used, start_potions);
    let v2 = compute_v2(root, ctx, Some(&state), replay_won, final_hp, actions);
    FinalOutcome {
        metric_won: replay_won,
        final_hp,
        potions_used,
        potions_held_at_start: start_potions,
        adjusted_final_hp: adj,
        final_hp_source: "replay".to_owned(),
        replay,
        metric_v2: Some(v2),
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn metric_matches_reference_py() {
        assert_eq!(metric(true, 40, 0, 3), (40, 40));
        assert_eq!(metric(true, 3, 1, 2), (3, -6));
        // 没打赢：生命归零、药水全丢
        assert_eq!(metric(false, 17, 1, 2), (0, -18));
        assert_eq!(metric(false, 0, 0, 0), (0, 0));
    }

    fn scenario_root(rel: &str) -> BattleState {
        let path = format!("{}/../{rel}", env!("CARGO_MANIFEST_DIR"));
        let sc: crate::scenario::Scenario = serde_json::from_slice(&std::fs::read(&path).unwrap()).unwrap();
        crate::scenario::build(&sc).unwrap()
    }

    fn solve(root: &BattleState) -> sts2_search::InCombatSolveResponse {
        let policy = sts2_search::SearchPolicy { beam_width: 10, max_nodes: 3000, time_budget_ms: 0, ..Default::default() };
        sts2_search::SearchEngine.solve_state(root, &policy, &Sts2Content).unwrap()
    }

    #[test]
    fn revive_probe_is_generic_kernel_death_check() {
        // 蜥蜴尾巴：生命归零时救回最大生命的一半；没有复活来源的根是 0。探测只动副本。
        let root = scenario_root("corpus/community/scenarios/q012-o051-ironclad-phrog-parasite-elite.json");
        let max_hp = root.player_creature().unwrap().max_hp;
        let hp = root.player_creature().unwrap().current_hp;
        assert_eq!(sts2_search::eval::probe_revive_hp(&root, &Sts2Content), (max_hp / 2).max(1));
        assert_eq!(root.player_creature().unwrap().current_hp, hp);
        let plain = scenario_root("corpus/community/scenarios/q013-o058-ironclad-queen-boss.json");
        assert_eq!(sts2_search::eval::probe_revive_hp(&plain, &Sts2Content), 0);
    }

    #[test]
    fn replays_root_with_pending_choice_in_process() {
        // 开局停在赌博筹码的选牌上：导出再导入会丢掉 pending，进程内回放则能走通。
        let root = scenario_root("corpus/community/scenarios/q003-o006-regent-soul-nexus-elite.json");
        assert!(root.pending.is_some());
        let resp = solve(&root);
        assert!(matches!(resp.actions.first(), Some(PlannedAction::TurnSetup { .. })));
        let f = evaluate(&root, &resp.actions, resp.stats.won, resp.stats.hp_lost, &SearchPolicy::default());
        assert!(f.replay.ok, "{:?}", f.replay.issues);
        assert_eq!(f.final_hp_source, "replay");
        assert_eq!(f.metric_won, resp.stats.won);
        if f.metric_won {
            // 战斗中回血只会让终局生命高于「开战生命 − 累计掉血」
            assert!(f.final_hp >= root.player.current_hp - resp.stats.hp_lost);
        }
    }

    #[test]
    fn truncated_or_bogus_actions_are_flagged() {
        let root = scenario_root("scenarios/silent-two-enemies.json");
        let resp = solve(&root);
        assert!(resp.stats.won);
        let ok = evaluate(&root, &resp.actions, true, resp.stats.hp_lost, &SearchPolicy::default());
        assert!(ok.replay.ok, "{:?}", ok.replay.issues);
        assert_eq!(ok.final_hp, root.player.current_hp - resp.stats.hp_lost);
        // 去掉最后一个动作：没打完，与「胜」不一致
        let cut = evaluate(&root, &resp.actions[..resp.actions.len() - 1], true, resp.stats.hp_lost, &SearchPolicy::default());
        assert!(!cut.replay.ok && !cut.replay.matches_search);
        assert!(!cut.metric_won);
        assert_eq!(cut.adjusted_final_hp, -POTION_HP_COST * cut.potions_held_at_start);
        // 打一张不存在的牌：走不通，退回下界估计
        let bogus = [PlannedAction::PlayCard { card_handle: 9999, target_handle: None, choices: None }];
        let b = evaluate(&root, &bogus, true, 5, &SearchPolicy::default());
        assert_eq!(b.final_hp_source, "lowerBoundFromHpLost");
        assert_eq!(b.final_hp, root.player.current_hp - 5);
    }

    fn belt(won: bool, hp: i32, max_hp: i32, slots: Vec<Option<PotionId>>, generated_mask: u16) -> EndBelt {
        EndBelt { won, final_hp: hp, slots, generated_mask, alchemize_count: 0, max_hp, gold_delta: 0 }
    }

    fn both(root: &BattleState, ctx: &MetricCtx, e: &EndBelt) -> (i64, i64) {
        (metric_v2_centi(root, ctx, e, V2Options::ALIGNED), metric_v2_centi(root, ctx, e, V2Options::LITERAL))
    }

    #[test]
    fn v2_uses_kernel_potion_values_and_options() {
        use PotionId::*;
        // 普通战，6 瓶：液态记忆 14、屈伸 9、格挡 9、熵酿 9、赌徒酿 18、迅捷 18
        let root = scenario_root("corpus/community/scenarios/q009-o037-silent-scrolls-of-biting-normal.json");
        let ctx = MetricCtx::new(&root, &SearchPolicy::default());
        let vals: Vec<i32> = root_potions(&root, &ctx.base).iter().map(|p| p.2).collect();
        assert_eq!(vals, [14, 9, 9, 9, 18, 18]);
        let full: Vec<Option<PotionId>> = root.player.potion_slots.to_vec();
        let max = root.player.max_hp;
        // 一瓶没用：两种口径都是终局生命本身
        assert_eq!(both(&root, &ctx, &belt(true, 60, max, full.clone(), 0)), (6000, 6000));
        // 喝掉液态记忆和屈伸：−23
        let mut used = full.clone();
        used[0] = None;
        used[1] = None;
        assert_eq!(both(&root, &ctx, &belt(true, 60, max, used.clone(), 0)), (3700, 3700));
        // 栏位 0 被战斗中生成的火焰药水占了：默认口径不计，字面口径 +9
        let mut g = used.clone();
        g[0] = Some(FirePotion);
        assert_eq!(both(&root, &ctx, &belt(true, 60, max, g, 1)), (3700, 4600));
        // 最大生命 +5：默认口径按求解器 +2/点
        assert_eq!(both(&root, &ctx, &belt(true, 60, max + 5, used.clone(), 0)), (4700, 3700));
        // 没打赢：生命归零、开战药水全丢（77）
        assert_eq!(both(&root, &ctx, &belt(false, 0, max, used.clone(), 0)), (-7700, -7700));
        // 药水栏满 + 预计掉落一瓶（补给抵扣 9）：默认口径扣掉，字面口径不扣
        let pol = SearchPolicy { predict_potion_reward: true, potion_reward_replacement_hp_credit: Some(9), ..Default::default() };
        let ctx2 = MetricCtx::new(&root, &pol);
        assert_eq!(both(&root, &ctx2, &belt(true, 60, max, used, 0)), (4600, 3700));
        // 玩家阈值覆盖照样生效
        let pol = SearchPolicy { potion_hp_threshold_overrides: [(FlexPotion, 30)].into_iter().collect(), ..Default::default() };
        let ctx3 = MetricCtx::new(&root, &pol);
        assert_eq!(root_potions(&root, &ctx3.base)[1].2, 30);
    }

    #[test]
    fn v2_follows_resource_pricing() {
        use sts2_search::pricing::{PotionTierCost, ResourcePricing};
        // 同一根（普通战，6 瓶：14、9、9、9、18、18），定价逐项改，默认口径跟着变、字面口径的生命仍 1:1
        let root = scenario_root("corpus/community/scenarios/q009-o037-silent-scrolls-of-biting-normal.json");
        let max = root.player.max_hp;
        let full: Vec<Option<PotionId>> = root.player.potion_slots.to_vec();
        let mut used1 = full.clone();
        used1[1] = None;
        let with = |pricing: ResourcePricing| MetricCtx::new(&root, &SearchPolicy { pricing, ..Default::default() });
        // 槽位价：第 1 栏 30，其余回退按种类
        let ctx = with(ResourcePricing { potion_slot_cost: vec![None, Some(30)], ..Default::default() });
        let vals: Vec<i32> = root_potions(&root, &ctx.base).iter().map(|p| p.2).collect();
        assert_eq!(vals, [14, 30, 9, 9, 18, 18]);
        assert_eq!(both(&root, &ctx, &belt(true, 60, max, used1.clone(), 0)), (3000, 3000));
        // 按档：普通药 5
        let ctx = with(ResourcePricing { potion_tier_cost: PotionTierCost { normal: 5, ..Default::default() }, ..Default::default() });
        assert_eq!(root_potions(&root, &ctx.base).iter().map(|p| p.2).collect::<Vec<_>>(), [14, 5, 5, 5, 18, 18]);
        // 这一场每点生命 0.6：默认口径 60 × 60，字面口径仍 6000
        let ctx = with(ResourcePricing { hp_centi_per_point_override: Some(60), ..Default::default() });
        assert_eq!(both(&root, &ctx, &belt(true, 60, max, full.clone(), 0)), (3600, 6000));
        // 最大生命 +5、单价 5 点
        let ctx = with(ResourcePricing { max_hp_gain_centi: 500, ..Default::default() });
        assert_eq!(both(&root, &ctx, &belt(true, 60, max + 5, full.clone(), 0)), (8500, 6000));
        // 金币 +20、每金币 0.15 点 → 3 点（与求解器同样取整到整点）
        let ctx = with(ResourcePricing { gold_centi_per_point: 15, ..Default::default() });
        let mut g = belt(true, 60, max, full.clone(), 0);
        g.gold_delta = 20;
        assert_eq!(both(&root, &ctx, &g), (6300, 6000));
        // 缺省定价下金币不计
        assert_eq!(both(&root, &MetricCtx::new(&root, &SearchPolicy::default()), &g), (6000, 6000));
    }

    #[test]
    fn v2_boss_relief_relic_heal_and_fairy() {
        // 第 2 幕首领（幕末回血）：生命按 35%，药水全价；燃烧之血战后 +6
        let root = scenario_root("corpus/community/scenarios/q003-o010-ironclad-knowledge-demon-boss.json");
        let ctx = MetricCtx::new(&root, &SearchPolicy::default());
        let full: Vec<Option<PotionId>> = root.player.potion_slots.to_vec();
        let one_used = vec![None, full[1]];
        assert_eq!(both(&root, &ctx, &belt(true, 50, 109, one_used, 0)), (56 * 35 - 900, 5000 - 900));
        // 终局首领：生命 20%，药水每瓶 0.5
        let root = scenario_root("corpus/community/scenarios/q013-o058-ironclad-queen-boss.json");
        let ctx = MetricCtx::new(&root, &SearchPolicy::default());
        assert_eq!(both(&root, &ctx, &belt(true, 40, 121, vec![None, None], 0)), (46 * 20 - 50, 4000 - 900));
        assert_eq!(both(&root, &ctx, &belt(false, 0, 121, vec![None, None], 0)), (-50, -900));
        // 瓶装妖精自动触发：按价值扣
        let root = scenario_root("corpus/community/scenarios/q003-o009-ironclad-decimillipede-elite.json");
        let ctx = MetricCtx::new(&root, &SearchPolicy::default());
        assert_eq!(both(&root, &ctx, &belt(true, 27, 90, vec![None, None], 0)), (3300 - 900, 2700 - 900));
    }

    #[test]
    fn v2_win_never_below_loss_and_replay_fields() {
        let root = scenario_root("scenarios/silent-two-enemies.json");
        let resp = solve(&root);
        let f = evaluate(&root, &resp.actions, resp.stats.won, resp.stats.hp_lost, &SearchPolicy::default());
        let m = f.metric_v2.as_ref().unwrap();
        assert_eq!(m.version, METRIC_VERSION);
        assert_eq!(MetricKind::V2.centi(&f), Some(m.adjusted_centi));
        assert_eq!(MetricKind::V1.centi(&f), Some(i64::from(f.adjusted_final_hp) * 100));
        let ctx = MetricCtx::new(&root, &SearchPolicy::default());
        let lose = belt(false, 0, root.player.max_hp, root.player.potion_slots.to_vec(), 0);
        let win1 = belt(true, 1, root.player.max_hp, vec![None; root.player.potion_slots.len()], 0);
        for o in [V2Options::ALIGNED, V2Options::LITERAL] {
            assert!(metric_v2_centi(&root, &ctx, &win1, o) > metric_v2_centi(&root, &ctx, &lose, o));
        }
        assert_eq!(fmt_centi(4100), "41");
        assert_eq!(fmt_centi(-1255), "-12.55");
        assert!(MetricKind::parse("v3").is_err());
    }
}
