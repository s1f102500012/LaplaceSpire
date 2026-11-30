//! 「逐回合重解」精修：求解得到路线后，沿当前最好的路线依次在第 2、3、…、N+1 回合开头把前缀定住，
//! 从那个状态用同一策略重新求解，「前缀 + 新后缀」在进程内从根整条回放验证，按口径（v2 默认口径，
//! 胜负优先）严格更好才换成新路线；之后沿新路线继续往后重解。
//!
//! - 中途状态由根状态克隆后逐个执行动作得到，不经过导出/导入。
//! - 重解时回合上限扣掉前缀已过的回合数，总回合上限不变（搜索的回合上限是相对起点的）。
//! - 第 t 步只依赖前 t−1 步的结果，所以 N = 5 的记录（`steps[i].best_after`）就是 N = 1…4 各自的结果，
//!   不用重跑；结果确定、可复现（不限时、并行度 1 时）。
//! - 额外展开的节点数、耗时、转移数都计入合计。
//! - 不带总预算时（[`solve`]）主求解与每次重解各用策略里的 `time_budget_ms`；[`solve_budgeted`] 让它们共用一个墙钟预算。

use serde::{Deserialize, Serialize};
use std::sync::atomic::{AtomicBool, Ordering};
use std::time::{Duration, Instant};
use sts2_content::Sts2Content;
use sts2_kernel::{BattleState, StepOutcome};
use sts2_search::{InCombatSolveResponse, PlannedAction, SearchEngine, SearchPolicy};

use crate::outcome::{self, FinalOutcome, MetricCtx, MetricKind};

/// 一次重解的记录。
#[derive(Clone, Debug, PartialEq, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct RefineStep {
    /// 第几次重解（1 起）：在当前最好路线的第 step+1 回合开头定住前缀。
    pub step: usize,
    /// 前缀长度（动作数）。
    pub prefix_len: usize,
    pub nodes_expanded: usize,
    pub elapsed_ms: u64,
    pub transition_count: u64,
    /// 候选（前缀 + 新后缀）的口径值（centi）；求解失败为 None。
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub candidate_centi: Option<i64>,
    #[serde(default)]
    pub candidate_won: bool,
    pub candidate_replay_ok: bool,
    /// 是否换成了这条候选。
    pub adopted: bool,
    /// 这一步之后的最好结果（即 `--refine-turns step` 的结果）。
    pub best_after: BestSnapshot,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub error: Option<String>,
}

#[derive(Clone, Debug, PartialEq, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct BestSnapshot {
    pub won: bool,
    pub final_hp: i32,
    pub adjusted_final_hp: i32,
    pub v2_centi: i64,
    pub v2_literal_centi: i64,
    /// 到这一步为止的节点合计（主求解 + 前面各次重解）。
    pub nodes_total: usize,
}

#[derive(Clone, Debug, PartialEq, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct RefineInfo {
    /// 要求的重解回合数 N。
    pub turns: usize,
    /// 实际做了的重解次数（路线回合数不够时少于 N）。
    pub solves: usize,
    pub nodes_main: usize,
    pub nodes_extra: usize,
    /// 主求解本身的结果（即不精修）。
    pub main: BestSnapshot,
    pub steps: Vec<RefineStep>,
}

/// 求解（可带精修）的完整结果。
pub struct Solved {
    pub resp: InCombatSolveResponse,
    /// 最终路线（精修换过路线时不同于主求解的 `resp.actions`）。
    pub actions: Vec<PlannedAction>,
    /// 最终路线的搜索声称：胜负与相对根的累计掉血。
    pub claimed_won: bool,
    pub claimed_hp_lost: i32,
    pub final_outcome: FinalOutcome,
    pub nodes_total: usize,
    pub elapsed_ms_total: u64,
    pub transition_count_total: u64,
    pub refine: Option<RefineInfo>,
    /// 带总预算（[`solve_budgeted`]）时的计时记录。
    pub timing: Option<TimingInfo>,
}

/// 比较键：先胜负，再口径值，再原始终局生命。
fn key(f: &FinalOutcome, metric: MetricKind) -> (bool, i64, i32) {
    (f.metric_won, metric.centi(f).unwrap_or(i64::MIN), f.final_hp)
}

fn snapshot(f: &FinalOutcome, nodes_total: usize) -> BestSnapshot {
    let m = f.metric_v2.as_ref();
    BestSnapshot {
        won: f.metric_won,
        final_hp: f.final_hp,
        adjusted_final_hp: f.adjusted_final_hp,
        v2_centi: m.map_or(0, |m| m.adjusted_centi),
        v2_literal_centi: m.map_or(0, |m| m.literal_centi),
        nodes_total,
    }
}

/// 第 t 个结束回合之后的动作下标（即第 t+1 回合开头）；路线不够长或在那之前就结束了返回 None。
pub fn turn_start(actions: &[PlannedAction], t: usize) -> Option<usize> {
    let mut seen = 0;
    for (i, a) in actions.iter().enumerate() {
        if matches!(a, PlannedAction::EndTurn { .. }) {
            seen += 1;
            if seen == t {
                return (i + 1 < actions.len()).then_some(i + 1);
            }
        }
    }
    None
}

/// 从根执行前 k 个动作得到中途状态；战斗已结束、停在待决选择或执行失败时报错。
fn state_after(root: &BattleState, actions: &[PlannedAction], k: usize) -> Result<BattleState, String> {
    let mut s = root.clone();
    for (i, a) in actions[..k].iter().enumerate() {
        match outcome::apply(&mut s, a) {
            Ok(StepOutcome::CombatEnded { .. }) => return Err(format!("战斗在第 {} 步就结束了", i + 1)),
            Ok(StepOutcome::NeedsChoice(_)) => return Err(format!("第 {} 步后停在待决选择上", i + 1)),
            Ok(StepOutcome::Completed) => {}
            Err(e) => return Err(format!("第 {} 步执行失败: {e}", i + 1)),
        }
    }
    Ok(s)
}

/// 求解；`refine_turns > 0` 时做逐回合重解精修，按 `metric` 取最好。
///
/// 不带总预算：主求解与每次重解各用 `policy.time_budget_ms`（0 = 不限时），重解的时间**不**算在同一个预算里。
/// 要「主求解 + 重解」共用一个墙钟预算，用 [`solve_budgeted`]。
pub fn solve(root: &BattleState, policy: &SearchPolicy, refine_turns: usize, metric: MetricKind) -> Result<Solved, String> {
    let mut solver = |s: &BattleState, p: &SearchPolicy| SearchEngine.solve_state(s, p, &Sts2Content).map_err(|e| e.to_string());
    solve_core::<WallClock>(root, policy, refine_turns, metric, None, &mut solver, None)
}

/// 总墙钟预算：主求解与逐回合重解共用（`sts2 solve --total-ms`）。
#[derive(Clone, Copy, Debug, PartialEq)]
pub struct TimeBudget {
    /// 总预算（毫秒），从根导入完成后开始算。
    pub total_ms: u64,
    /// 主求解最多占总预算的比例（0 < x ≤ 1）。不重解时主求解拿满总预算。
    pub main_share: f64,
    /// 硬停余量：到 `total_ms + grace_ms` 时置取消标志，搜索交回手里最好的路线。
    pub grace_ms: u64,
}

/// 主求解占总预算的默认比例：一半。理由见 `docs/TIMED-VERSUS-2026-12-01.md`「主求解比例」：
/// 不限时的生产配置 + 重解 3 回合在恢复语料上主求解约占全部展开节点的 41%；主求解的结果是重解的出发点和
/// 兜底，0.5 秒档给太少会让主求解本身被截断；主求解没用完的时间全部顺延给重解。
pub const DEFAULT_MAIN_SHARE: f64 = 0.5;
/// 剩余时间少于这个数就不再开始新的一次重解（一次搜索的准备工作本身要几毫秒，开始了也搜不出东西，只会超时）。
pub const MIN_STEP_MS: u64 = 20;

impl TimeBudget {
    pub fn new(total_ms: u64, main_share: f64, grace_ms: u64) -> Result<Self, String> {
        if total_ms == 0 {
            return Err("总预算必须大于 0".to_owned());
        }
        if !(main_share > 0.0 && main_share <= 1.0) {
            return Err(format!("主求解比例必须在 (0, 1] 内：{main_share}"));
        }
        Ok(Self { total_ms, main_share, grace_ms })
    }

    /// 默认硬停余量：max(50 ms, 预算的 10%)。
    pub fn default_grace_ms(total_ms: u64) -> u64 {
        (total_ms / 10).max(50)
    }

    /// 主求解的软预算（毫秒）：不重解时 = 总预算，否则 = 总预算 × 比例（至少 1）。
    pub fn main_ms(&self, refine_turns: usize) -> u64 {
        if refine_turns == 0 {
            return self.total_ms;
        }
        ((self.total_ms as f64 * self.main_share).round() as u64).clamp(1, self.total_ms)
    }

    /// 已用 `elapsed_ms`、包括这一次还剩 `left` 次重解时，这一次的软预算：剩余时间均分（前面没用完的顺延）；
    /// 剩余不足 [`MIN_STEP_MS`] 返回 None（不再开始）。
    pub fn step_ms(&self, elapsed_ms: u64, left: usize) -> Option<u64> {
        let rem = self.total_ms.saturating_sub(elapsed_ms);
        if rem < MIN_STEP_MS {
            return None;
        }
        Some((rem / left.max(1) as u64).max(1))
    }

    pub fn hard_ms(&self) -> u64 {
        self.total_ms.saturating_add(self.grace_ms)
    }
}

/// 计时用的钟；单元测试里换成手动拨的钟。
pub trait Clock {
    fn elapsed_ms(&self) -> u64;
}

pub struct WallClock(Instant);

impl WallClock {
    pub fn start() -> Self {
        Self(Instant::now())
    }
}

impl Clock for WallClock {
    fn elapsed_ms(&self) -> u64 {
        self.0.elapsed().as_millis() as u64
    }
}

/// 带总预算时的计时记录。
#[derive(Clone, Debug, PartialEq, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct TimingInfo {
    pub total_ms: u64,
    pub main_share: f64,
    pub grace_ms: u64,
    /// 主求解拿到的软预算。
    pub main_budget_ms: u64,
    /// 主求解的墙钟（含搜索的准备与收尾）。
    pub main_wall_ms: u64,
    /// 每次重解拿到的软预算（与 `refine.steps` 一一对应）。
    pub step_budget_ms: Vec<u64>,
    /// 每次重解的墙钟（含候选回放打分）。
    pub step_wall_ms: Vec<u64>,
    /// 从根导入完成到交回结果的墙钟。
    pub wall_ms: u64,
    /// 重解为什么停：`done`（做满或路线回合不够）、`deadline`（剩余时间不足以再开始一次）、`hardStop`（到了硬停时刻）。
    pub stopped_by: String,
    /// 硬停标志是否被置过（搜索中途被取消，交回的是当时手里最好的路线）。
    pub hard_stopped: bool,
}

/// 带总墙钟预算求解：主求解先用 `budget.main_ms()`，剩余时间逐次分给重解，到时间不再开始新的重解；
/// 到 `total + grace` 时置取消标志硬停（搜索收到取消后交回手里最好的路线）。不会比主求解差：重解只在严格更好时采用。
pub fn solve_budgeted(
    root: &BattleState,
    policy: &SearchPolicy,
    refine_turns: usize,
    metric: MetricKind,
    budget: &TimeBudget,
) -> Result<Solved, String> {
    let clock = WallClock::start();
    let cancel = std::sync::Arc::new(AtomicBool::new(false));
    let done = std::sync::Arc::new(AtomicBool::new(false));
    let hard = Duration::from_millis(budget.hard_ms());
    let watchdog = {
        let (cancel, done) = (cancel.clone(), done.clone());
        let deadline = clock.0 + hard;
        std::thread::spawn(move || {
            while !done.load(Ordering::Acquire) {
                let now = Instant::now();
                if now >= deadline {
                    cancel.store(true, Ordering::Release);
                    return;
                }
                std::thread::park_timeout(deadline - now);
            }
        })
    };
    let c2 = cancel.clone();
    let mut solver = move |s: &BattleState, p: &SearchPolicy| {
        SearchEngine.solve_state_with_controls(s, p, &Sts2Content, &c2, None).map_err(|e| e.to_string())
    };
    let res = solve_core(root, policy, refine_turns, metric, Some((budget, &clock)), &mut solver, Some(&cancel));
    done.store(true, Ordering::Release);
    watchdog.thread().unpark();
    let _ = watchdog.join();
    res
}

type SolverFn<'a> = dyn FnMut(&BattleState, &SearchPolicy) -> Result<InCombatSolveResponse, String> + 'a;

fn solve_core<C: Clock>(
    root: &BattleState,
    policy: &SearchPolicy,
    refine_turns: usize,
    metric: MetricKind,
    budget: Option<(&TimeBudget, &C)>,
    solver: &mut SolverFn<'_>,
    hard_stop: Option<&AtomicBool>,
) -> Result<Solved, String> {
    let ctx = MetricCtx::new(root, policy);
    let root_lost = root.player.cumulative_hp_lost;
    let stopped = || hard_stop.is_some_and(|c| c.load(Ordering::Acquire));
    let mut main_pol;
    let main_policy = match budget {
        Some((b, clock)) => {
            main_pol = policy.clone();
            main_pol.time_budget_ms = b.main_ms(refine_turns).saturating_sub(clock.elapsed_ms()).max(1);
            &main_pol
        }
        None => policy,
    };
    let main_budget_ms = main_policy.time_budget_ms;
    let resp = solver(root, main_policy).map_err(|e| format!("求解失败: {e}"))?;
    let main_wall_ms = budget.map_or(0, |(_, c)| c.elapsed_ms());
    let mut best_actions = resp.actions.clone();
    let mut best_claim = (resp.stats.won, resp.stats.hp_lost - root_lost);
    let mut best_fo = outcome::evaluate_with(root, &ctx, &best_actions, best_claim.0, best_claim.1);
    let mut nodes_total = resp.nodes_expanded;
    let mut elapsed = resp.stats.elapsed_ms;
    let mut transitions = resp.stats.transition_count;
    let main = snapshot(&best_fo, nodes_total);
    let mut steps = Vec::new();
    let mut step_budget_ms = Vec::new();
    let mut step_wall_ms = Vec::new();
    let mut stopped_by = "done";
    for t in 1..=refine_turns {
        if stopped() {
            stopped_by = "hardStop";
            break;
        }
        let step_budget = match budget {
            Some((b, clock)) => match b.step_ms(clock.elapsed_ms(), refine_turns - t + 1) {
                Some(ms) => Some(ms),
                None => {
                    stopped_by = "deadline";
                    break;
                }
            },
            None => None,
        };
        let step_started = budget.map_or(0, |(_, c)| c.elapsed_ms());
        let Some(k) = turn_start(&best_actions, t) else { break };
        let s = match state_after(root, &best_actions, k) {
            Ok(s) => s,
            Err(_) => break,
        };
        let mut pol = policy.clone();
        let elapsed_turns = s.player.turn_number - root.player.turn_number;
        pol.max_turns = (policy.max_turns - elapsed_turns).max(1);
        if let Some(ms) = step_budget {
            pol.time_budget_ms = ms;
        }
        let mut step = RefineStep {
            step: t,
            prefix_len: k,
            nodes_expanded: 0,
            elapsed_ms: 0,
            transition_count: 0,
            candidate_centi: None,
            candidate_won: false,
            candidate_replay_ok: false,
            adopted: false,
            best_after: main.clone(),
            error: None,
        };
        // 参照路线诊断开着时，给这一步的各趟标签加前缀（关着时什么都不做）
        sts2_search::ref_trace::set_prefix(&format!("精修{t}(前缀{k})/"));
        let solved = solver(&s, &pol);
        sts2_search::ref_trace::set_prefix("");
        match solved {
            Ok(r) => {
                step.nodes_expanded = r.nodes_expanded;
                step.elapsed_ms = r.stats.elapsed_ms;
                step.transition_count = r.stats.transition_count;
                nodes_total += r.nodes_expanded;
                elapsed += r.stats.elapsed_ms;
                transitions += r.stats.transition_count;
                let cand: Vec<PlannedAction> = best_actions[..k].iter().chain(r.actions.iter()).cloned().collect();
                let claim = (r.stats.won, r.stats.hp_lost - root_lost);
                let fo = outcome::evaluate_with(root, &ctx, &cand, claim.0, claim.1);
                step.candidate_centi = metric.centi(&fo);
                step.candidate_won = fo.metric_won;
                step.candidate_replay_ok = fo.replay.ok;
                if fo.replay.ok && key(&fo, metric) > key(&best_fo, metric) {
                    step.adopted = true;
                    best_actions = cand;
                    best_claim = claim;
                    best_fo = fo;
                }
            }
            Err(e) => step.error = Some(format!("求解失败: {e}")),
        }
        step.best_after = snapshot(&best_fo, nodes_total);
        steps.push(step);
        if let Some(ms) = step_budget {
            step_budget_ms.push(ms);
            step_wall_ms.push(budget.map_or(0, |(_, c)| c.elapsed_ms()).saturating_sub(step_started));
        }
    }
    if stopped() && stopped_by == "done" && refine_turns > steps.len() {
        stopped_by = "hardStop";
    }
    let timing = budget.map(|(b, clock)| TimingInfo {
        total_ms: b.total_ms,
        main_share: b.main_share,
        grace_ms: b.grace_ms,
        main_budget_ms,
        main_wall_ms,
        step_budget_ms,
        step_wall_ms,
        wall_ms: clock.elapsed_ms(),
        stopped_by: stopped_by.to_owned(),
        hard_stopped: stopped(),
    });
    let refine = (refine_turns > 0).then(|| RefineInfo {
        turns: refine_turns,
        solves: steps.len(),
        nodes_main: resp.nodes_expanded,
        nodes_extra: nodes_total - resp.nodes_expanded,
        main,
        steps,
    });
    Ok(Solved {
        resp,
        actions: best_actions,
        claimed_won: best_claim.0,
        claimed_hp_lost: best_claim.1,
        final_outcome: best_fo,
        nodes_total,
        elapsed_ms_total: elapsed,
        transition_count_total: transitions,
        refine,
        timing,
    })
}

#[cfg(test)]
mod tests {
    use super::*;

    fn scenario_root(rel: &str) -> BattleState {
        let path = format!("{}/../{rel}", env!("CARGO_MANIFEST_DIR"));
        let sc: crate::scenario::Scenario = serde_json::from_slice(&std::fs::read(&path).unwrap()).unwrap();
        crate::scenario::build(&sc).unwrap()
    }

    #[test]
    fn turn_start_finds_boundaries() {
        let end = PlannedAction::EndTurn { choices: None };
        let play = PlannedAction::PlayCard { card_handle: 1, target_handle: None, choices: None };
        let a = vec![play.clone(), end.clone(), play.clone(), end.clone(), play.clone()];
        assert_eq!(turn_start(&a, 1), Some(2));
        assert_eq!(turn_start(&a, 2), Some(4));
        assert_eq!(turn_start(&a, 3), None);
        // 最后一个动作是结束回合（战斗在敌人回合结束）：之后没有可重解的回合
        assert_eq!(turn_start(&a[..4], 2), None);
    }

    #[test]
    fn refine_is_deterministic_prefix_consistent_and_never_worse() {
        let root = scenario_root("scenarios/silent-two-enemies.json");
        let policy = SearchPolicy { beam_width: 6, max_nodes: 2000, time_budget_ms: 0, ..Default::default() };
        let plain = solve(&root, &policy, 0, MetricKind::V2).unwrap();
        assert!(plain.refine.is_none());
        let r3 = solve(&root, &policy, 3, MetricKind::V2).unwrap();
        let info = r3.refine.as_ref().unwrap();
        // 主求解与不精修完全相同
        assert_eq!(info.main.nodes_total, plain.nodes_total);
        assert_eq!(info.main.v2_centi, plain.final_outcome.metric_v2.as_ref().unwrap().adjusted_centi);
        // 节点如实累加
        assert_eq!(r3.nodes_total, info.nodes_main + info.nodes_extra);
        assert_eq!(info.nodes_extra, info.steps.iter().map(|s| s.nodes_expanded).sum::<usize>());
        // 每一步之后都不比之前差
        let mut prev = (info.main.won, info.main.v2_centi);
        for s in &info.steps {
            let cur = (s.best_after.won, s.best_after.v2_centi);
            assert!(cur >= prev, "{cur:?} < {prev:?}");
            prev = cur;
        }
        assert!(r3.final_outcome.replay.ok, "{:?}", r3.final_outcome.replay.issues);
        // 前缀一致：N = 1 的结果就是 N = 3 第 1 步之后的结果；重跑一遍完全相同
        let no_time = |mut i: RefineInfo| {
            for s in &mut i.steps {
                s.elapsed_ms = 0;
            }
            i
        };
        let r1 = solve(&root, &policy, 1, MetricKind::V2).unwrap();
        if !info.steps.is_empty() {
            let a = no_time(r1.refine.clone().unwrap()).steps.remove(0);
            let b = no_time(info.clone()).steps.remove(0);
            assert_eq!(a, b);
        }
        let again = solve(&root, &policy, 3, MetricKind::V2).unwrap();
        assert_eq!(again.actions, r3.actions);
        assert_eq!(again.refine.map(no_time), r3.refine.clone().map(no_time));
    }

    #[test]
    fn time_budget_arithmetic() {
        assert!(TimeBudget::new(0, 0.5, 0).is_err());
        assert!(TimeBudget::new(100, 0.0, 0).is_err());
        assert!(TimeBudget::new(100, 1.5, 0).is_err());
        let b = TimeBudget::new(3000, 0.5, 300).unwrap();
        // 不重解：主求解拿满；重解：按比例
        assert_eq!(b.main_ms(0), 3000);
        assert_eq!(b.main_ms(3), 1500);
        assert_eq!(b.hard_ms(), 3300);
        // 剩余均分（前面没用完的顺延）
        assert_eq!(b.step_ms(1500, 3), Some(500));
        assert_eq!(b.step_ms(600, 3), Some(800));
        assert_eq!(b.step_ms(2900, 1), Some(100));
        // 不足 MIN_STEP_MS 不再开始；超时也不再开始
        assert_eq!(b.step_ms(3000 - MIN_STEP_MS + 1, 1), None);
        assert_eq!(b.step_ms(5000, 2), None);
        assert_eq!(TimeBudget::default_grace_ms(500), 50);
        assert_eq!(TimeBudget::default_grace_ms(30_000), 3000);
        // 极小预算主求解至少 1 毫秒
        assert_eq!(TimeBudget::new(1, 0.1, 0).unwrap().main_ms(3), 1);
    }

    /// 手动拨的钟：每次调求解器拨快固定毫秒数，不靠真实睡眠。
    struct FakeClock(std::cell::Cell<u64>);
    impl Clock for FakeClock {
        fn elapsed_ms(&self) -> u64 {
            self.0.get()
        }
    }

    #[test]
    fn budgeted_refine_splits_remaining_time_and_stops_at_deadline() {
        let root = scenario_root("scenarios/silent-two-enemies.json");
        let policy = SearchPolicy { beam_width: 6, max_nodes: 2000, time_budget_ms: 0, ..Default::default() };
        // 参照：不限时的同一配置先确认路线至少有 4 个回合（否则重解次数受路线长度限制，测不到截止）
        let plain = solve(&root, &policy, 3, MetricKind::V2).unwrap();
        assert_eq!(plain.refine.as_ref().unwrap().solves, 3, "测试场景的路线太短");
        assert!(plain.timing.is_none());

        let clock = FakeClock(std::cell::Cell::new(0));
        let budget = TimeBudget::new(100, 0.5, 10).unwrap();
        let seen = std::cell::RefCell::new(Vec::new());
        // 每次求解「花」40 毫秒：主求解预算 50，0→40；第 1 次重解剩 60、还剩 3 次 → 20，40→80；
        // 第 2 次剩 20（≥ MIN_STEP_MS）、还剩 2 次 → 10，80→120；第 3 次时已超过总预算，不再开始。
        let mut solver = |s: &BattleState, p: &SearchPolicy| {
            seen.borrow_mut().push(p.time_budget_ms);
            clock.0.set(clock.0.get() + 40);
            let mut q = p.clone();
            q.time_budget_ms = 0; // 真搜索不限时（结果确定），只检查传进来的预算
            SearchEngine.solve_state(s, &q, &Sts2Content).map_err(|e| e.to_string())
        };
        let r = solve_core(&root, &policy, 3, MetricKind::V2, Some((&budget, &clock)), &mut solver, None).unwrap();
        assert_eq!(*seen.borrow(), vec![50, 20, 10]);
        let t = r.timing.as_ref().unwrap();
        assert_eq!(t.main_budget_ms, 50);
        assert_eq!(t.main_wall_ms, 40);
        assert_eq!(t.step_budget_ms, vec![20, 10]);
        assert_eq!(t.step_wall_ms, vec![40, 40]);
        assert_eq!(t.wall_ms, 120);
        assert_eq!(t.stopped_by, "deadline");
        assert!(!t.hard_stopped);
        let info = r.refine.as_ref().unwrap();
        assert_eq!(info.solves, 2);
        // 前两次重解与不限时的完全相同（求解器内部不限时），所以结果是不限时 N=2 的结果
        assert_eq!(info.steps[1].best_after, plain.refine.as_ref().unwrap().steps[1].best_after);
        // 不会比主求解差
        assert!((info.steps[1].best_after.won, info.steps[1].best_after.v2_centi) >= (info.main.won, info.main.v2_centi));

        // 不重解：主求解拿满总预算
        clock.0.set(0);
        seen.borrow_mut().clear();
        let r0 = solve_core(&root, &policy, 0, MetricKind::V2, Some((&budget, &clock)), &mut solver, None).unwrap();
        assert_eq!(*seen.borrow(), vec![100]);
        assert_eq!(r0.timing.as_ref().unwrap().stopped_by, "done");

        // 硬停标志已置：主求解照常交回，不再开始重解
        clock.0.set(0);
        seen.borrow_mut().clear();
        let flag = AtomicBool::new(true);
        let rh = solve_core(&root, &policy, 3, MetricKind::V2, Some((&budget, &clock)), &mut solver, Some(&flag)).unwrap();
        assert_eq!(seen.borrow().len(), 1);
        let th = rh.timing.unwrap();
        assert_eq!(th.stopped_by, "hardStop");
        assert!(th.hard_stopped);
        assert!(rh.final_outcome.replay.ok);
    }

    /// 极小的真实预算：照样交回可回放的路线，计时记录齐全，看门狗线程正常退出（不断言具体耗时）。
    #[test]
    fn tiny_real_budget_returns_replayable_route() {
        let root = scenario_root("scenarios/silent-two-enemies.json");
        let policy = SearchPolicy { beam_width: 6, max_nodes: 2000, time_budget_ms: 0, ..Default::default() };
        let b = TimeBudget::new(1, 0.5, 0).unwrap();
        let r = solve_budgeted(&root, &policy, 3, MetricKind::V2, &b).unwrap();
        assert!(r.final_outcome.replay.ok, "{:?}", r.final_outcome.replay.issues);
        let t = r.timing.unwrap();
        assert_eq!(t.total_ms, 1);
        assert_eq!(t.step_budget_ms.len(), r.refine.as_ref().unwrap().solves);
        assert_eq!(t.step_wall_ms.len(), t.step_budget_ms.len());
    }

    #[test]
    fn defeat_rescue_only_touches_lost_roots_and_never_worsens() {
        // 默认开；策略文件不写这个键时也是开
        assert!(SearchPolicy::default().defeat_rescue);
        let p: SearchPolicy = serde_json::from_value(serde_json::to_value(SearchPolicy::default()).unwrap()).unwrap();
        assert!(p.defeat_rescue);
        let base = SearchPolicy {
            beam_width: 8,
            max_nodes: 3000,
            time_budget_ms: 0,
            use_beam_width_portfolio: true,
            ..Default::default()
        };
        let off = SearchPolicy { defeat_rescue: false, ..base.clone() };
        // 打赢的根：开关前后逐字相同
        let won_root = scenario_root("scenarios/bench-mawler.json");
        let a = SearchEngine.solve_state(&won_root, &base, &Sts2Content).unwrap();
        let b = SearchEngine.solve_state(&won_root, &off, &Sts2Content).unwrap();
        assert!(a.stats.won);
        assert_eq!(a.actions, b.actions);
        assert_eq!(a.nodes_expanded, b.nodes_expanded);
        // 输掉的根：救援多搜，结果不会更差
        let lost_root = scenario_root("scenarios/bench-queen.json");
        let without = SearchEngine.solve_state(&lost_root, &off, &Sts2Content).unwrap();
        let with = SearchEngine.solve_state(&lost_root, &base, &Sts2Content).unwrap();
        assert!(!without.stats.won);
        assert!(with.nodes_expanded > without.nodes_expanded);
        if !with.stats.won {
            // 都没赢时，救援结果按 is_better_run_output 至少与原结果持平：回放后的终局不低于原结果
            let fo_w = outcome::evaluate(&lost_root, &with.actions, with.stats.won, with.stats.hp_lost, &base);
            let fo_o = outcome::evaluate(&lost_root, &without.actions, without.stats.won, without.stats.hp_lost, &base);
            assert!(fo_w.metric_won >= fo_o.metric_won);
        }
        // 确定性：重跑相同
        let again = SearchEngine.solve_state(&lost_root, &base, &Sts2Content).unwrap();
        assert_eq!(again.actions, with.actions);
        assert_eq!(again.nodes_expanded, with.nodes_expanded);
    }

}
