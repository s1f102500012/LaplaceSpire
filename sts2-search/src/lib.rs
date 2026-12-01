pub mod arena;
pub mod boss_tempo;
pub mod coordinator;
pub mod early_turn;
pub mod escort;
pub mod eval;
pub mod hash;
pub mod novelty;
pub mod opening_export;
pub mod packer;
pub mod por;
pub mod portfolio;
pub mod pricing;
pub mod pruning;
pub mod ref_trace;
pub mod rollout;
pub mod tt;
pub mod victory_pool;

use boss_tempo::BossTempoSearchOptions;
use coordinator::CombatSearchCoordinator;
pub use coordinator::{SolverResources, active_solver_resources, with_solver_resources};
use eval::{
    BossHpStrategy, PotionSlotDirective, RelicCounterRule, SolverPotionPolicy, SolverTheftPolicy,
};
use novelty::{NoveltyPortfolioBudget, NoveltySearchOptions};
use portfolio::PortfolioSchedulingMode;
use serde::{Deserialize, Serialize};
use std::collections::BTreeMap;
use std::sync::atomic::AtomicBool;
use sts2_kernel::snapshot::import_live_state;
use sts2_kernel::{BattleState, ContentDispatcher, GrowthCounters, KernelError};
use sts2_types::{CardId, PotionId};

#[derive(Clone, Copy, Debug, Eq, PartialEq, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct AccelerationFlags {
    pub enable_por: bool,
    pub enable_hand_potion_dedup: bool,
    pub enable_multiset_choice_dedup: bool,
    pub enable_end_turn_prefix_reuse: bool,
    pub enable_forced_end_turn_compression: bool,
    pub enable_closure_pruning: bool,
}

impl Default for AccelerationFlags {
    fn default() -> Self {
        Self {
            enable_por: true,
            enable_hand_potion_dedup: true,
            enable_multiset_choice_dedup: true,
            enable_end_turn_prefix_reuse: true,
            enable_forced_end_turn_compression: false,
            enable_closure_pruning: true,
        }
    }
}

impl AccelerationFlags {
    pub fn none() -> Self {
        Self {
            enable_por: false,
            enable_hand_potion_dedup: false,
            enable_multiset_choice_dedup: false,
            enable_end_turn_prefix_reuse: false,
            enable_forced_end_turn_compression: false,
            enable_closure_pruning: false,
        }
    }
}

#[derive(Clone, Debug, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct SearchPolicy {
    pub beam_width: usize,
    pub max_nodes: usize,
    pub time_budget_ms: u64,
    pub allow_potions: bool,
    /// 关掉时跳过 11 种带随机的药水（`uses_rng`：AttackPotion、DistilledChaos、EntropicBrew 等），**不排除任何牌**。
    /// 名副其实的新名是 `allowRngPotions`，输入时与旧名 `allowRandomCards` 等价，行为不变。
    /// 序列化仍写旧名：常驻句柄（`resident.rs`）与 `sts2` 的策略文件按「序列化后的键」校验覆盖表，结果文件也按
    /// 键比较，改序列化名会让现有宿主发的 `allowRandomCards` 被拒。Rust 字段名同样沿用旧名，读它请用
    /// [`SearchPolicy::allow_rng_potions`]。
    #[serde(rename = "allowRandomCards", alias = "allowRngPotions")]
    pub allow_random_cards: bool,
    #[serde(default = "default_dop")]
    pub max_degree_of_parallelism: usize,
    #[serde(default)]
    pub potion_policy: SolverPotionPolicy,
    #[serde(default)]
    pub potion_directives: Vec<PotionSlotDirective>,
    #[serde(default)]
    pub potion_hp_threshold_overrides: BTreeMap<PotionId, i32>,
    #[serde(default)]
    pub predict_potion_reward: bool,
    #[serde(default)]
    pub potion_reward_replacement_hp_credit: Option<i32>,
    #[serde(default = "default_true")]
    pub relic_strategy_enabled: bool,
    #[serde(default)]
    pub relic_counter_rules: Vec<RelicCounterRule>,
    #[serde(default)]
    pub growth_budgets: GrowthCounters,
    /// 跨战斗资源定价（终局生命权重、最大生命、药水按槽位 / 按档、金币、复活惩罚……），整体或部分下发；
    /// 省掉的字段取缺省（= 收拢前的常量，行为不变）。见 `pricing::ResourcePricing` 与
    /// `docs/reference/resource-pricing.md`。成长单价仍是上面的 `growthBudgets`、遗物目标仍是 `relicCounterRules`。
    #[serde(default)]
    pub pricing: pricing::ResourcePricing,
    #[serde(default)]
    pub brightest_flame_max_hp_loss_limit: Option<i32>,
    #[serde(default)]
    pub initial_brightest_flame_max_hp_spent: i32,
    #[serde(default)]
    pub ignore_long_term_rewards: bool,
    #[serde(default)]
    pub act_transition_boss_hp_strategy: BossHpStrategy,
    #[serde(default)]
    pub final_boss_hp_strategy: BossHpStrategy,
    #[serde(default)]
    pub is_non_final_act3_boss: bool,
    #[serde(default)]
    pub prior_battle_hp_lost: i32,
    #[serde(default)]
    pub theft_policy: SolverTheftPolicy,
    #[serde(default)]
    pub use_beam_width_portfolio: bool,
    #[serde(default)]
    pub beam_width_portfolio_widths: Option<Vec<usize>>,
    #[serde(default = "default_true")]
    pub beam_width_portfolio_plain_baseline_member: bool,
    #[serde(default = "default_true")]
    pub reallocated_refinement_portfolio: bool,
    #[serde(default)]
    pub offensive_refinement_portfolio: bool,
    #[serde(default)]
    pub bounded_offensive_refinement_portfolio: bool,
    #[serde(default = "default_true")]
    pub stop_portfolio_at_hp_target: bool,
    #[serde(default)]
    pub portfolio_scheduling_mode: PortfolioSchedulingMode,
    #[serde(default)]
    pub use_novelty_search: bool,
    #[serde(default)]
    pub adaptive_novelty_refinement: bool,
    #[serde(default)]
    pub novelty_options: NoveltySearchOptions,
    #[serde(default)]
    pub novelty_budget: NoveltyPortfolioBudget,
    #[serde(default)]
    pub early_turn_exploration_depth: i32,
    #[serde(default)]
    pub early_turn_exploration_budget_ms: u64,
    #[serde(default)]
    pub use_boss_tempo_search: bool,
    #[serde(default)]
    pub boss_tempo_options: BossTempoSearchOptions,
    #[serde(default)]
    pub acceptable_battle_hp_loss: i32,
    #[serde(default = "default_true")]
    pub stop_at_acceptable_battle_hp_loss: bool,
    /// 败局救援：自适应分级全部跑完仍一条胜路都没有时，再按同样的级序重搜一遍，回合内束放宽
    /// （`coordinator::DEFEAT_RESCUE_MID_TURN_WIDTH_MULT` 倍），只在比原结果更好时采用。打赢了的根不受影响。
    #[serde(default = "default_true")]
    pub defeat_rescue: bool,
    /// 胜利后的回合截断：找到 V 最好的胜利（结束于第 T 回合）后，只再展开到第 T+N 回合。
    /// 「干净零代价」的胜利（零受伤、零药价、不可能回血或成长）仍是 T+1，与这个键无关。
    #[serde(default = "default_post_victory_extra_turns")]
    pub post_victory_extra_turns: i32,
    /// 自适应分级追加级（第 4 级起，只在节点上限大于 15 万时存在）的触发口径。false（默认）：第 3 级
    /// 跑过、且仍满足「还需要加宽」（沿用第 3 级阈值）才继续。true：不论前三级停在哪，只要预算有剩、
    /// 当前最好还没达标（零掉血、零付费药、生命项无法再改进）就继续加宽。
    #[serde(default)]
    pub adaptive_extra_tiers_until_target: bool,
    /// 节点分里生命 / 未挡来伤 / 格挡等权重用哪一组（单点对照实验，见 `docs/search/eval-single-point.md`）。
    /// `legacy`（默认）＝移植时的旧值；`csharp`＝上游现行 C# 的整组值（各评估模式连生命权重一起换）；
    /// `csharpThreatBlock`＝只把未挡来伤与格挡对齐 C#。
    #[serde(default)]
    pub eval_weight_set: eval::EvalWeightSet,
    /// 为真时 `evalWeightSet` 只用在普通战（非精英、非首领房间），精英与首领仍用 `legacy`。按房间类型分模式，不看具体内容。
    #[serde(default)]
    pub eval_weight_set_normal_only: bool,
    /// 终选比较器（回合内 `cmp_eval_cand` 与各段之间 `is_better_run_output`）在 V 与长期生命差打平后，
    /// 先比本场受伤与用药数、再比结束回合（C# 现行次序）。默认 false：先比结束回合。
    #[serde(default)]
    pub tie_break_hp_lost_first: bool,
    /// 首领战节点分（非终局）里生命与未挡来伤按满价计（C# 现行：中途不折算，只在胜利结算与终选时折算；
    /// Offense 模式下这两项按 55%）。默认 false：中途也按首领折算（生命 35% / 20%，非致死来伤 /5、/4）。
    #[serde(default)]
    pub boss_mid_combat_full_hp: bool,
    /// 显式能力铺垫权重的上限（`clamp(-24, 上限)`）。默认 30（移植时的值）；C# 现行 48。
    #[serde(default = "default_explicit_power_setup_cap")]
    pub explicit_power_setup_cap: i32,
    /// 未触发的复活来源计入有效血量的百分比。0（默认）关闭。大于 0 时，根上先由内核实测「生命归零会不会被救、
    /// 救回多少」（`eval::probe_revive_hp`，通用，不按具体遗物 / 药水写特判）；有复活来源时，非终局节点里
    /// 生命低于 复活回血 × 百分比 或来伤致死的局面再实测一次，生命项按 max(当前生命, 复活回血 × 百分比)，
    /// 致死判定按 当前生命 + 复活回血。
    #[serde(default)]
    pub revive_effective_hp_percent: i32,
    /// 回合内束截断的排列克隆上限（0 = 关；默认 1，见 `docs/search/inturn-experiments.md`）：每个克隆
    /// 签名（见 `cloneSignature`）在一次回合内截断里最多先进 N 个（同签名按主分数取前 N），挑完座位有剩
    /// 再按主分数补满。
    #[serde(default = "default_clone_cap")]
    pub mid_turn_clone_cap: u16,
    /// 回合边界（短名单与最终截断）的排列克隆上限（0 = 关；默认 1）。
    #[serde(default = "default_clone_cap")]
    pub boundary_clone_cap: u16,
    /// 克隆签名：`orderFree`（默认）= 顺序无关局面哈希（只合并真正的出牌次序克隆）；
    /// `tactical` = 照上游 C# 的战术签名（回合、药水、生命、敌血、能量、防御、铺场……，更粗）。
    #[serde(default)]
    pub clone_signature: CloneSignatureKind,
    /// 回合内截断里各小生境（生存 / 速攻 / 铺场 / 第 5 类）份额的缩放百分比（100 = 现值，默认），
    /// 缩下来的座位归主分数。回合边界不受影响。
    #[serde(default = "default_pct_100")]
    pub mid_turn_niche_scale_pct: u16,
    /// 回合内截断里主分数座位至少占小生境余额的百分比（0 = 不设；默认 60）。回合边界不受影响。
    #[serde(default = "default_mid_turn_primary_floor_pct")]
    pub mid_turn_primary_floor_pct: u16,
    /// 许付费药那一段（B 段）截断时零药桶的名额百分比（默认 35）。
    #[serde(default = "default_phase_b_zero_bucket_pct")]
    pub phase_b_zero_bucket_pct: u16,
    /// B 段零药桶名额按分数自适应（默认关）：= 全体按主分数前「束宽」名里零药节点的个数，
    /// 夹在 `phase_b_zero_bucket_pct` 与 80% 之间。
    #[serde(default)]
    pub phase_b_zero_bucket_adaptive: bool,
    /// 只给评测噪声底用的扰动键（0 = 关，默认）：非 0 时，回合内 / 回合边界束截断里主分数等
    /// 打平项都相同、要靠局面哈希定先后的那一步，改用「局面哈希 ⊕ 盐」再混合后的值比较。
    /// 只改变真正打平的候选之间的先后（例如同一顺序无关局面的哪一份排列克隆被留下），
    /// 不改打分、配额与分级。见 `docs/eval/noise-floor.md`。
    #[serde(default)]
    pub tie_break_salt: u64,
    /// 只给评测噪声底用的扰动键（0 = 关，默认）：束截断（回合内、回合边界短名单与最终截断）用来排序的
    /// 主分数与推演分乘 1 + 幅度 × u，幅度以百万分之一计（2000 = ±0.2%），u ∈ [-1, 1) 是
    /// （局面哈希，`rankJitterSeed`）的确定函数，同一局面同一种子扰动相同、结果可复现。
    /// 不改终选比较器用的 V、配额与分级。
    #[serde(default)]
    pub rank_jitter_ppm: u32,
    /// 排序分扰动的种子（只在 `rankJitterPpm` 非 0 时有意义）。
    #[serde(default)]
    pub rank_jitter_seed: u64,
    #[serde(default)]
    pub potion_free_beam_width: Option<usize>,
    #[serde(default)]
    pub potion_beam_width: Option<usize>,
    #[serde(default = "default_max_turns")]
    pub max_turns: i32,
    #[serde(default = "default_max_card_branches")]
    pub max_card_branches_per_node: usize,
    #[serde(default = "default_max_pile_choice_branches")]
    pub max_pile_choice_branches_per_action: usize,
    #[serde(default = "default_max_hand_choice_branches")]
    pub max_hand_choice_branches_per_action: usize,
    #[serde(default = "default_transposition_entry_limit")]
    pub transposition_entry_limit: usize,
    #[serde(default)]
    pub accelerations: AccelerationFlags,
}

fn default_true() -> bool {
    true
}

fn default_post_victory_extra_turns() -> i32 {
    4
}

fn default_explicit_power_setup_cap() -> i32 {
    eval::LEGACY_EXPLICIT_POWER_SETUP_CAP
}

fn default_clone_cap() -> u16 {
    1
}

// 默认关：调试集上有小收益（60 时 r0 +42），保留集与全语料复跑没有确认（见 docs/INTURN-EXPERIMENTS 第 4.5 节）。
fn default_mid_turn_primary_floor_pct() -> u16 {
    0
}

fn default_pct_100() -> u16 {
    100
}

fn default_phase_b_zero_bucket_pct() -> u16 {
    35
}

/// 回合内 / 回合边界排列克隆上限用的签名。
#[derive(Clone, Copy, Debug, Default, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub enum CloneSignatureKind {
    /// 顺序无关局面哈希（`packer::hash_order_free_key`）。
    #[default]
    OrderFree,
    /// 上游 C# 的战术签名（`HotBeamRetention.ComputeTacticalSignature` 的字段）。
    Tactical,
}

fn default_dop() -> usize {
    1
}

fn default_max_turns() -> i32 {
    16
}

fn default_max_card_branches() -> usize {
    32
}

fn default_max_pile_choice_branches() -> usize {
    18
}

fn default_max_hand_choice_branches() -> usize {
    24
}

fn default_transposition_entry_limit() -> usize {
    1_000_000
}

impl SearchPolicy {
    pub fn allows_explicit_potion_use(
        &self,
        slot: usize,
        potion_id: PotionId,
        force_all_disabled: bool,
    ) -> bool {
        if force_all_disabled || !self.allow_potions {
            return false;
        }
        if let Some(d) = self
            .potion_directives
            .iter()
            .find(|d| d.slot == slot && d.potion_id == potion_id)
        {
            d.directive != eval::SolverPotionDirective::Disabled
        } else {
            self.potion_policy != SolverPotionPolicy::Disabled
        }
    }

    pub fn allows_any_potion(&self) -> bool {
        if !self.allow_potions {
            return false;
        }
        self.potion_policy != SolverPotionPolicy::Disabled
            || self
                .potion_directives
                .iter()
                .any(|d| d.directive != eval::SolverPotionDirective::Disabled)
    }

    pub fn potion_directive_for(
        &self,
        slot: usize,
        potion_id: PotionId,
    ) -> eval::SolverPotionDirective {
        if let Some(d) = self
            .potion_directives
            .iter()
            .find(|d| d.slot == slot && d.potion_id == potion_id)
        {
            d.directive
        } else if self.potion_policy == SolverPotionPolicy::Disabled {
            eval::SolverPotionDirective::Disabled
        } else {
            eval::SolverPotionDirective::Smart
        }
    }

    pub fn forced_bit_for(&self, slot: usize, potion_id: PotionId) -> Option<u32> {
        self.potion_directives
            .iter()
            .enumerate()
            .find(|(_, d)| {
                d.directive == eval::SolverPotionDirective::Force
                    && d.slot == slot
                    && d.potion_id == potion_id
            })
            .map(|(i, _)| i as u32)
    }

    pub fn all_forced_potion_mask(&self) -> u64 {
        let mut mask = 0u64;
        for (i, d) in self.potion_directives.iter().enumerate().take(64) {
            if d.directive == eval::SolverPotionDirective::Force {
                mask |= 1u64 << i;
            }
        }
        mask
    }

    pub fn forced_directive_count(&self) -> usize {
        self.potion_directives
            .iter()
            .filter(|d| d.directive == eval::SolverPotionDirective::Force)
            .count()
    }

    pub fn minimum_required_potion_uses(&self) -> usize {
        self.forced_directive_count().max(usize::from(
            self.potion_policy == SolverPotionPolicy::RequireAtLeastOne,
        ))
    }
}

impl SearchPolicy {
    /// 是否允许使用 11 种带随机的药水（策略键 `allowRngPotions`，旧名 `allowRandomCards`）。
    #[inline(always)]
    pub fn allow_rng_potions(&self) -> bool {
        self.allow_random_cards
    }
}

impl Default for SearchPolicy {
    fn default() -> Self {
        Self {
            beam_width: 60,
            max_nodes: 120_000,
            time_budget_ms: 120_000,
            allow_potions: true,
            allow_random_cards: false,
            max_degree_of_parallelism: 1,
            potion_policy: SolverPotionPolicy::Smart,
            potion_directives: Vec::new(),
            potion_hp_threshold_overrides: BTreeMap::new(),
            predict_potion_reward: false,
            potion_reward_replacement_hp_credit: None,
            relic_strategy_enabled: true,
            relic_counter_rules: Vec::new(),
            growth_budgets: GrowthCounters::default(),
            pricing: pricing::ResourcePricing::default(),
            brightest_flame_max_hp_loss_limit: None,
            initial_brightest_flame_max_hp_spent: 0,
            ignore_long_term_rewards: false,
            act_transition_boss_hp_strategy: BossHpStrategy::ProgressionFirst,
            final_boss_hp_strategy: BossHpStrategy::ProgressionFirst,
            is_non_final_act3_boss: false,
            prior_battle_hp_lost: 0,
            theft_policy: SolverTheftPolicy::Ignore,
            use_beam_width_portfolio: false,
            beam_width_portfolio_widths: None,
            beam_width_portfolio_plain_baseline_member: true,
            reallocated_refinement_portfolio: true,
            offensive_refinement_portfolio: false,
            bounded_offensive_refinement_portfolio: false,
            stop_portfolio_at_hp_target: true,
            portfolio_scheduling_mode: PortfolioSchedulingMode::Sequential,
            use_novelty_search: false,
            adaptive_novelty_refinement: false,
            novelty_options: NoveltySearchOptions::default(),
            novelty_budget: NoveltyPortfolioBudget::default(),
            early_turn_exploration_depth: 0,
            early_turn_exploration_budget_ms: 0,
            use_boss_tempo_search: false,
            boss_tempo_options: BossTempoSearchOptions::default(),
            acceptable_battle_hp_loss: 0,
            stop_at_acceptable_battle_hp_loss: true,
            defeat_rescue: true,
            post_victory_extra_turns: default_post_victory_extra_turns(),
            adaptive_extra_tiers_until_target: false,
            eval_weight_set: eval::EvalWeightSet::Legacy,
            eval_weight_set_normal_only: false,
            tie_break_hp_lost_first: false,
            boss_mid_combat_full_hp: false,
            explicit_power_setup_cap: default_explicit_power_setup_cap(),
            revive_effective_hp_percent: 0,
            mid_turn_clone_cap: default_clone_cap(),
            boundary_clone_cap: default_clone_cap(),
            clone_signature: CloneSignatureKind::OrderFree,
            mid_turn_niche_scale_pct: default_pct_100(),
            mid_turn_primary_floor_pct: default_mid_turn_primary_floor_pct(),
            phase_b_zero_bucket_pct: default_phase_b_zero_bucket_pct(),
            phase_b_zero_bucket_adaptive: false,
            tie_break_salt: 0,
            rank_jitter_ppm: 0,
            rank_jitter_seed: 0,
            potion_free_beam_width: None,
            potion_beam_width: None,
            max_turns: default_max_turns(),
            max_card_branches_per_node: default_max_card_branches(),
            max_pile_choice_branches_per_action: default_max_pile_choice_branches(),
            max_hand_choice_branches_per_action: default_max_hand_choice_branches(),
            transposition_entry_limit: default_transposition_entry_limit(),
            accelerations: AccelerationFlags::default(),
        }
    }
}

#[derive(Clone, Debug, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct InCombatSolveRequest {
    pub policy: SearchPolicy,
    pub root_state_json: Option<sts2_kernel::snapshot::LiveStateJson>,
    pub trace_tag: Option<String>,
}

#[derive(Clone, Debug, Eq, PartialEq, Serialize, Deserialize)]
#[serde(tag = "kind")]
pub enum PlannedAction {
    #[serde(rename_all = "camelCase")]
    TurnSetup {
        choices: Option<Vec<Vec<usize>>>,
    },
    #[serde(rename_all = "camelCase")]
    PlayCard {
        card_handle: i32,
        target_handle: Option<i32>,
        choices: Option<Vec<Vec<usize>>>,
    },
    #[serde(rename_all = "camelCase")]
    UsePotion {
        potion_slot: usize,
        potion_id: PotionId,
        target_handle: Option<i32>,
        choices: Option<Vec<Vec<usize>>>,
    },
    #[serde(rename_all = "camelCase")]
    EndTurn {
        choices: Option<Vec<Vec<usize>>>,
    },
}

#[derive(Clone, Debug, Default, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct SearchStatistics {
    pub won: bool,
    pub strategic_hp_deficit: i32,
    /// 选中路线从求解的根起掉的血：终局累计掉血减根状态的累计掉血（根之前本场已掉的不算），
    /// 与「从根逐步执行这条路线、终局 `cumulative_hp_lost` 减根的」同一口径。
    pub hp_lost: i32,
    pub potion_count: usize,
    pub transition_count: u64,
    pub choice_replay_attempts: u64,
    pub tt_branches_pruned: u64,
    pub incumbent_branches_pruned: u64,
    pub por_branches_pruned: u64,
    pub avg_packed_state_bytes: u64,
    pub elapsed_ms: u64,
    pub closure_healing_certified: bool,
    pub closure_growth_zero_certified: bool,
    pub termination: String,
    /// 选中路线的整场结算 V = 长期生命差 − 药水机会成本（centi，按本场定价 `pricing`）；
    /// 终选在胜负、存活、复活、偷窃之后按它排序。评测口径 `metricV2.solverObjectiveCenti` 应与它相同。
    #[serde(default)]
    pub solver_objective_centi: i64,
}

#[derive(Clone, Debug, Default, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct SearchProgress {
    pub nodes_expanded: usize,
    pub transition_count: u64,
    pub choice_replay_attempts: u64,
    pub current_turn: i32,
    pub best_won: bool,
    /// 目前最好的胜利路线从根起掉的血（口径同 [`SearchStatistics::hp_lost`]）。
    pub best_hp_lost: Option<i32>,
    pub elapsed_ms: u64,
}

#[derive(Clone, Debug, Default, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct InCombatSolveResponse {
    pub actions: Vec<PlannedAction>,
    pub score: i64,
    pub nodes_expanded: usize,
    pub terminal_cards_hint: Vec<CardId>,
    #[serde(default)]
    pub stats: SearchStatistics,
}

#[derive(Clone, Copy, Debug, Default)]
pub struct SearchEngine;

impl SearchEngine {
    pub fn solve_state(
        &self,
        root: &BattleState,
        policy: &SearchPolicy,
        content: &(dyn ContentDispatcher + Sync),
    ) -> Result<InCombatSolveResponse, KernelError> {
        let cancel = AtomicBool::new(false);
        self.solve_state_with_controls(root, policy, content, &cancel, None)
    }

    pub fn solve_state_with_controls(
        &self,
        root: &BattleState,
        policy: &SearchPolicy,
        content: &(dyn ContentDispatcher + Sync),
        cancel: &AtomicBool,
        progress_cb: Option<&(dyn Fn(&SearchProgress) + Sync)>,
    ) -> Result<InCombatSolveResponse, KernelError> {
        CombatSearchCoordinator::solve(root, policy, content, cancel, progress_cb)
    }

    pub fn solve(
        &self,
        request: &InCombatSolveRequest,
        content: &(dyn ContentDispatcher + Sync),
    ) -> Result<InCombatSolveResponse, KernelError> {
        let Some(ref live_json) = request.root_state_json else {
            return Err(KernelError::unsupported(
                "SearchEngine",
                "missing_root_state_json".to_owned(),
            ));
        };
        let state = import_live_state(live_json, content)?;
        self.solve_state(&state, &request.policy, content)
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn search_scaffold_types_and_round_trip() {
        let req = InCombatSolveRequest {
            policy: SearchPolicy {
                beam_width: 64,
                max_nodes: 2048,
                time_budget_ms: 250,
                allow_potions: true,
                allow_random_cards: false,
                ..Default::default()
            },
            root_state_json: None,
            trace_tag: Some("smoke".to_owned()),
        };
        let json = serde_json::to_string(&req).unwrap();
        let round_trip: InCombatSolveRequest = serde_json::from_str(&json).unwrap();
        assert_eq!(round_trip.policy.beam_width, 64);

        let action = PlannedAction::PlayCard {
            card_handle: 1,
            target_handle: Some(2),
            choices: Some(vec![vec![0]]),
        };
        let ajson = serde_json::to_string(&action).unwrap();
        assert!(ajson.contains("PlayCard"));
    }
}
