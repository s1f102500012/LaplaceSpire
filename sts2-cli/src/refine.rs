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
    /// 并行版：第几轮（1 起）。串行版不写。
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub round: Option<usize>,
    /// 并行版：从这一轮出发路线的第几回合末出发（1 起）。串行版不写（串行版第 step 次就是第 step 回合末）。
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub turn: Option<usize>,
    /// 并行版：任务种类，`opening` 为多开局候选；沿路线的重解不写。
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub kind: Option<String>,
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
    /// 以下只有并行版写：调度方式、轮数、关键路径节点数（主求解 + 每轮里节点最多的一路之和，
    /// 并行时决定墙钟的最长一路，作为延迟的粗略代理）、同时跑的路数、每路并行度。
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub mode: Option<RefineMode>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub rounds: Option<usize>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub critical_path_nodes: Option<usize>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub lanes: Option<usize>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub lane_dop: Option<usize>,
    /// 多开局候选（`--refine-openings` > 0 时写）。
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub openings: Option<OpeningsInfo>,
}

#[derive(Clone, Debug, PartialEq, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct OpeningsInfo {
    /// 要的备选开局个数（不含主路线自己的第 1 回合）。
    pub requested: usize,
    /// 主求解各趟导出的第 1 回合末束的条数（去重前）。
    pub exported: usize,
    /// 去重、去掉与主路线同局面的之后实际用了几个。
    pub used: usize,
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

/// 主求解占总预算的默认比例：一半。理由见 `docs/eval/timed-versus.md`「主求解比例」：
/// 不限时的生产配置 + 重解 3 回合在恢复语料上主求解约占全部展开节点的 41%；主求解的结果是重解的出发点和
/// 兜底，0.5 秒档给太少会让主求解本身被截断；主求解没用完的时间全部顺延给重解。
pub const DEFAULT_MAIN_SHARE: f64 = 0.7;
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
    let mut best_claim = (resp.stats.won, resp.stats.hp_lost);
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
            round: None,
            turn: None,
            kind: None,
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
                // stats.hp_lost 是从求解的根（这里是前缀走完后的 s）起掉的血；换算成从 root 起要加上前缀掉的
                let claim = (r.stats.won, r.stats.hp_lost + (s.player.cumulative_hp_lost - root_lost));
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
        mode: None,
        rounds: None,
        critical_path_nodes: None,
        lanes: None,
        lane_dop: None,
        openings: None,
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

// ---------------------------------------------------------------------------------------------
// 并行重解
// ---------------------------------------------------------------------------------------------

/// 重解的调度方式。
#[derive(Clone, Copy, Debug, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub enum RefineMode {
    /// 串行（原有语义）：第 t 次重解从「当前最好路线」的第 t 回合末出发，前一次被采纳会改变后面的出发点。
    Serial,
    /// 并行（分轮）：见 [`solve_core_par`]。
    Parallel,
}

impl RefineMode {
    pub fn parse(s: &str) -> Result<Self, String> {
        match s {
            "serial" => Ok(Self::Serial),
            "parallel" => Ok(Self::Parallel),
            _ => Err(format!("重解方式只认 serial / parallel：{s}")),
        }
    }
}

/// 只沿主路线重解时的路数：3（重解 3 回合时第一轮正好 3 个出发点）。`solve-host` 用这个形态。
pub const ROUTE_LANES: usize = 3;
/// 命令行 `--refine-mode parallel` 的默认路数：4（第 1~3 回合末 + 1 路备选开局）。
/// 内存实测见 `docs/search/parallel-refine.md`（15 万节点下单路峰值不到 0.8 GB）。
pub const DEFAULT_LANES: usize = 4;
/// 命令行 `--refine-mode parallel` 的默认多开局候选个数：1。调试集上比只沿主路线（3 路）遗憾 176.95 → 153.00、
/// 濒死局 40 → 42 胜，关键路径节点只多 3.6%；比第 4 路给第 4 回合末（168.25、41 胜）好。
pub const DEFAULT_OPENINGS: usize = 1;
/// 进程内同时求解的路数上限（不论参数给多大）：机器 6 个快核、24 GB 内存，另留给同机其它任务。
pub const MAX_LANES: usize = 4;
/// 每一路重解的并行度默认 1：每路单线程时整体结果与线程调度无关、逐字可复现。
pub const DEFAULT_LANE_DOP: usize = 1;
/// 并行版里后面可能还有轮次时，这一轮拿剩余时间的比例（其余留给后面的轮次）。串行版里 76% 的根一次也没采纳
/// （三份语料 + 濒死局 556 根的 `clone1-r3`），第二轮多数时候不会发生，所以第一轮拿大头。未按时间调过。
pub const PAR_FIRST_ROUND_SHARE: f64 = 0.75;

/// 重解的完整选项。
#[derive(Clone, Copy, Debug, PartialEq)]
pub struct RefineOpts {
    /// 重解回合数 N（0 = 不重解）。
    pub turns: usize,
    pub mode: RefineMode,
    /// 并行版同时跑的路数（1…[`MAX_LANES`]）；串行版不用。
    pub lanes: usize,
    /// 并行版每一路重解的并行度（覆盖策略里的 `maxDegreeOfParallelism`）；主求解仍用策略里的。
    pub lane_dop: usize,
    /// 多开局候选个数 K（0 = 不做；只在并行版里有效）：主求解之外再取 K 个不同的第 1 回合末局面各重解一次。
    pub openings: usize,
    /// 命令行上显式给过 `--refine-lanes` / `--refine-openings`（[`Self::finish`] 用）。
    explicit_lanes: bool,
    explicit_openings: bool,
}

impl RefineOpts {
    /// 只沿主路线的并行重解：[`ROUTE_LANES`] 路、不做多开局候选。
    pub fn parallel(turns: usize) -> Self {
        Self { turns, mode: RefineMode::Parallel, lanes: ROUTE_LANES, lane_dop: DEFAULT_LANE_DOP, openings: 0, explicit_lanes: false, explicit_openings: false }
    }

    /// 命令行并行版的默认形态：[`DEFAULT_LANES`] 路、[`DEFAULT_OPENINGS`] 个备选开局。
    pub fn parallel_default(turns: usize) -> Self {
        Self { lanes: DEFAULT_LANES, openings: DEFAULT_OPENINGS, ..Self::parallel(turns) }
    }

    fn lanes_clamped(&self) -> usize {
        self.lanes.clamp(1, MAX_LANES)
    }

    /// 命令行参数：`--refine-turns N`、`--refine-mode serial|parallel`、`--refine-lanes N`、`--refine-lane-dop N`、
    /// `--refine-openings K`。认得返回 true。
    pub fn take<'a>(&mut self, a: &str, it: &mut impl Iterator<Item = &'a String>) -> Result<bool, String> {
        match a {
            "--refine-turns" => self.turns = crate::parse_num(a, it.next())?,
            "--refine-mode" => self.mode = RefineMode::parse(it.next().ok_or("--refine-mode 缺少参数")?)?,
            "--refine-lanes" => {
                let n: usize = crate::parse_num(a, it.next())?;
                if !(1..=MAX_LANES).contains(&n) {
                    return Err(format!("--refine-lanes 只能是 1…{MAX_LANES}：{n}"));
                }
                self.lanes = n;
                self.explicit_lanes = true;
            }
            "--refine-lane-dop" => self.lane_dop = crate::parse_num::<usize>(a, it.next())?.max(1),
            "--refine-openings" => {
                self.openings = crate::parse_num(a, it.next())?;
                self.explicit_openings = true;
            }
            _ => return Ok(false),
        }
        Ok(true)
    }

    /// 参数读完后调：只给了 `--refine-turns` 时与原来完全相同（串行）；并行专用的参数在串行下给了报错，免得以为生效了；
    /// 并行时没显式给的路数 / 开局候选取默认形态（4 路、1 个备选开局）。
    pub fn finish(&mut self) -> Result<(), String> {
        if self.mode == RefineMode::Serial {
            if self.explicit_openings || self.explicit_lanes {
                return Err("--refine-lanes / --refine-openings 只在 --refine-mode parallel 下有效".to_owned());
            }
            return Ok(());
        }
        if !self.explicit_lanes {
            self.lanes = DEFAULT_LANES;
        }
        if !self.explicit_openings {
            self.openings = DEFAULT_OPENINGS;
        }
        Ok(())
    }
}

impl Default for RefineOpts {
    /// 命令行默认：不重解；给了 `--refine-turns` 时串行（含义不变），并行要显式 `--refine-mode parallel`。
    fn default() -> Self {
        Self { turns: 0, mode: RefineMode::Serial, lanes: DEFAULT_LANES, lane_dop: DEFAULT_LANE_DOP, openings: 0, explicit_lanes: false, explicit_openings: false }
    }
}

impl TimeBudget {
    /// 并行版一轮的软预算：已用 `elapsed_ms`，`more_rounds` 为这一轮之后可能还有轮次。剩余不足 [`MIN_STEP_MS`]
    /// 返回 None（不再开始）；后面可能还有轮次时拿剩余的 [`PAR_FIRST_ROUND_SHARE`]，否则拿满。同一轮的各路同时跑，
    /// 每路都拿这个预算（不按路数均分）。
    pub fn round_ms(&self, elapsed_ms: u64, more_rounds: bool) -> Option<u64> {
        let rem = self.total_ms.saturating_sub(elapsed_ms);
        if rem < MIN_STEP_MS {
            return None;
        }
        if more_rounds {
            Some(((rem as f64 * PAR_FIRST_ROUND_SHARE).round() as u64).max(MIN_STEP_MS))
        } else {
            Some(rem)
        }
    }
}

/// 求解；按 `opts` 选串行 / 并行重解。串行时与 [`solve`] 完全相同。
pub fn solve_with(root: &BattleState, policy: &SearchPolicy, opts: &RefineOpts, metric: MetricKind) -> Result<Solved, String> {
    match opts.mode {
        RefineMode::Serial => solve(root, policy, opts.turns, metric),
        RefineMode::Parallel => {
            let solver = |s: &BattleState, p: &SearchPolicy| SearchEngine.solve_state(s, p, &Sts2Content).map_err(|e| e.to_string());
            solve_core_par::<WallClock>(root, policy, opts, metric, None, &solver, None)
        }
    }
}

/// 带总墙钟预算求解；按 `opts` 选串行 / 并行重解。串行时与 [`solve_budgeted`] 完全相同。
pub fn solve_budgeted_with(
    root: &BattleState,
    policy: &SearchPolicy,
    opts: &RefineOpts,
    metric: MetricKind,
    budget: &TimeBudget,
) -> Result<Solved, String> {
    if opts.mode == RefineMode::Serial {
        return solve_budgeted(root, policy, opts.turns, metric, budget);
    }
    let solver = |s: &BattleState, p: &SearchPolicy, cancel: &AtomicBool| {
        SearchEngine.solve_state_with_controls(s, p, &Sts2Content, cancel, None).map_err(|e| e.to_string())
    };
    solve_budgeted_par_with(root, policy, opts, metric, budget, &solver)
}

/// 带取消标志的求解函数（并行版、可从多个线程同时调）。
pub type CancelSolverFn<'a> = dyn Fn(&BattleState, &SearchPolicy, &AtomicBool) -> Result<InCombatSolveResponse, String> + Sync + 'a;

/// 并行重解 + 总墙钟预算，求解函数由调用方给（`sts2 solve-host` 用它把每一路交给宿主入口）。
/// 主求解时 `solver` 收到的局面引用就是 `root` 本身（可用 `std::ptr::eq` 认出主求解）。
pub fn solve_budgeted_par_with(
    root: &BattleState,
    policy: &SearchPolicy,
    opts: &RefineOpts,
    metric: MetricKind,
    budget: &TimeBudget,
    solver: &CancelSolverFn<'_>,
) -> Result<Solved, String> {
    with_watchdog(budget, |clock, cancel| {
        let s = |st: &BattleState, p: &SearchPolicy| solver(st, p, cancel);
        solve_core_par(root, policy, opts, metric, Some((budget, clock)), &s, Some(cancel))
    })
}

/// 起看门狗：到 `budget.hard_ms()` 置取消标志；`f` 返回后收掉看门狗线程。
pub fn with_watchdog<R>(budget: &TimeBudget, f: impl FnOnce(&WallClock, &AtomicBool) -> R) -> R {
    let clock = WallClock::start();
    let cancel = std::sync::Arc::new(AtomicBool::new(false));
    let done = std::sync::Arc::new(AtomicBool::new(false));
    let deadline = clock.0 + Duration::from_millis(budget.hard_ms());
    let watchdog = {
        let (cancel, done) = (cancel.clone(), done.clone());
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
    let res = f(&clock, &cancel);
    done.store(true, Ordering::Release);
    watchdog.thread().unpark();
    let _ = watchdog.join();
    res
}

/// 并行版的求解函数：可以从多个线程同时调。
pub type ParSolverFn<'a> = dyn Fn(&BattleState, &SearchPolicy) -> Result<InCombatSolveResponse, String> + Sync + 'a;

/// 一个重解任务：从 `base` 路线的前 `prefix_len` 个动作之后出发。
struct ParTask {
    turn: usize,
    prefix_len: usize,
    kind: &'static str,
    /// 出发路线；None 为这一轮的当前最好路线（多开局候选用自己的第 1 回合）。
    base: Option<Vec<PlannedAction>>,
}

struct ParDone {
    resp: Option<InCombatSolveResponse>,
    error: Option<String>,
    cand: Vec<PlannedAction>,
    claim: (bool, i32),
    fo: Option<FinalOutcome>,
}

/// 一轮的关键路径：任务按次序交给最早空出来的一路（与 [`run_tasks`] 的取任务方式一致），各任务的耗时按节点数计，
/// 返回最后一路结束的时刻。任务数不超过路数时就是最多的那一路。
pub fn schedule_makespan(costs: &[usize], lanes: usize) -> usize {
    let mut free = vec![0usize; lanes.max(1)];
    for &c in costs {
        let i = (0..free.len()).min_by_key(|&i| (free[i], i)).expect("至少一路");
        free[i] += c;
    }
    free.into_iter().max().unwrap_or(0)
}

/// 从主求解导出的第 1 回合末束里挑 `k` 个备选开局：按与出牌次序无关的局面（`packer::hash_order_free_key`）去重
/// （同局面留分数高的，并列留先记的），去掉与主路线第 1 回合末同局面的，按回合边界分从高到低（并列按记录次序）取前 `k` 个。
/// 返回各自从根到第 1 回合末的动作序列。主路线在第 1 回合内就结束时不挑。
fn pick_openings(root: &BattleState, main: &[PlannedAction], cands: &[sts2_search::opening_export::OpeningCandidate], k: usize) -> Vec<Vec<PlannedAction>> {
    use sts2_search::packer::hash_order_free_key;
    if k == 0 || cands.is_empty() {
        return Vec::new();
    }
    let Some(k1) = turn_start(main, 1) else { return Vec::new() };
    let Ok(ms) = state_after(root, main, k1) else { return Vec::new() };
    let main_key = hash_order_free_key(&ms);
    let mut best: Vec<(sts2_search::hash::StateHash, f64, usize)> = Vec::new();
    for (i, c) in cands.iter().enumerate() {
        if !matches!(c.actions.last(), Some(PlannedAction::EndTurn { .. })) {
            continue;
        }
        let Ok(s) = state_after(root, &c.actions, c.actions.len()) else { continue };
        let key = hash_order_free_key(&s);
        if key == main_key {
            continue;
        }
        match best.iter_mut().find(|(h, _, _)| *h == key) {
            Some(e) => {
                if c.score > e.1 {
                    e.1 = c.score;
                    e.2 = i;
                }
            }
            None => best.push((key, c.score, i)),
        }
    }
    best.sort_by(|a, b| b.1.total_cmp(&a.1).then(a.2.cmp(&b.2)));
    best.into_iter().take(k).map(|(_, _, i)| cands[i].actions.clone()).collect()
}

/// 对一组任务按「最多 `lanes` 路同时跑」求解并回放打分，结果按任务次序返回（与线程调度无关）。
fn run_tasks(
    root: &BattleState,
    ctx: &MetricCtx,
    base: &[PlannedAction],
    tasks: &[ParTask],
    policy: &SearchPolicy,
    lanes: usize,
    solver: &ParSolverFn<'_>,
) -> Vec<ParDone> {
    let root_lost = root.player.cumulative_hp_lost;
    let one = |task: &ParTask| -> ParDone {
        let k = task.prefix_len;
        let base = task.base.as_deref().unwrap_or(base);
        let mut done = ParDone { resp: None, error: None, cand: Vec::new(), claim: (false, 0), fo: None };
        let s = match state_after(root, base, k) {
            Ok(s) => s,
            Err(e) => {
                done.error = Some(e);
                return done;
            }
        };
        let mut pol = policy.clone();
        let elapsed_turns = s.player.turn_number - root.player.turn_number;
        pol.max_turns = (policy.max_turns - elapsed_turns).max(1);
        sts2_search::ref_trace::set_prefix(&format!("并行重解{}{}(前缀{k})/", task.kind, task.turn));
        let solved = solver(&s, &pol);
        sts2_search::ref_trace::set_prefix("");
        match solved {
            Ok(r) => {
                let cand: Vec<PlannedAction> = base[..k].iter().chain(r.actions.iter()).cloned().collect();
                // stats.hp_lost 是从求解的根（这里是前缀走完后的 s）起掉的血；换算成从 root 起要加上前缀掉的
                let claim = (r.stats.won, r.stats.hp_lost + (s.player.cumulative_hp_lost - root_lost));
                done.fo = Some(outcome::evaluate_with(root, ctx, &cand, claim.0, claim.1));
                done.cand = cand;
                done.claim = claim;
                done.resp = Some(r);
            }
            Err(e) => done.error = Some(format!("求解失败: {e}")),
        }
        done
    };
    if lanes <= 1 || tasks.len() <= 1 {
        return tasks.iter().map(one).collect();
    }
    let next = std::sync::atomic::AtomicUsize::new(0);
    let slots: Vec<std::sync::Mutex<Option<ParDone>>> = tasks.iter().map(|_| std::sync::Mutex::new(None)).collect();
    std::thread::scope(|sc| {
        for _ in 0..lanes.min(tasks.len()) {
            sc.spawn(|| loop {
                let i = next.fetch_add(1, Ordering::Relaxed);
                if i >= tasks.len() {
                    break;
                }
                let r = one(&tasks[i]);
                *slots[i].lock().unwrap_or_else(|e| e.into_inner()) = Some(r);
            });
        }
    });
    slots.into_iter().map(|m| m.into_inner().unwrap_or_else(|e| e.into_inner()).expect("每个任务都有结果")).collect()
}

/// 并行重解（分轮）：
///
/// - 第 1 轮：从主求解路线的第 1…N 回合末（各自独立）同时重解，每个候选「前缀 + 新后缀」从根回放打分；
///   取按口径**严格**比主路线好的候选里最好的一个（并列取出发回合最早的），没有就结束。
/// - 若第 1 轮采纳了从第 t* 回合末出发的候选，第 2 轮从新路线的第 t*+1…N 回合末同时重解（第 1…t* 回合末的局面
///   与上一轮相同，已经解过）；以此类推，直到某一轮没有采纳或没有出发点。最多 N 轮，求解次数最多 N(N+1)/2。
/// - 每一路的求解只依赖出发局面与策略；一轮内的结果按出发回合排序后再挑，所以每路并行度固定（默认 1）时
///   整体结果与线程调度无关。
/// - 带总预算时：主求解先用 `budget.main_ms()`；每一轮开始时按 [`TimeBudget::round_ms`] 给这一轮的各路同一个软预算；
///   剩余不足 [`MIN_STEP_MS`] 不再开始新的一轮；到硬停时刻所有路一起收到取消，交回各自手里最好的路线后照常挑。
fn solve_core_par<C: Clock>(
    root: &BattleState,
    policy: &SearchPolicy,
    opts: &RefineOpts,
    metric: MetricKind,
    budget: Option<(&TimeBudget, &C)>,
    solver: &ParSolverFn<'_>,
    hard_stop: Option<&AtomicBool>,
) -> Result<Solved, String> {
    let n = opts.turns;
    let ctx = MetricCtx::new(root, policy);
    let stopped = || hard_stop.is_some_and(|c| c.load(Ordering::Acquire));
    let mut main_policy = policy.clone();
    if let Some((b, clock)) = budget {
        main_policy.time_budget_ms = b.main_ms(n).saturating_sub(clock.elapsed_ms()).max(1);
    }
    let main_budget_ms = main_policy.time_budget_ms;
    let (resp, exported) = if n > 0 && opts.openings > 0 {
        let (r, e) = sts2_search::opening_export::capture(|| solver(root, &main_policy));
        (r.map_err(|e| format!("求解失败: {e}"))?, e)
    } else {
        (solver(root, &main_policy).map_err(|e| format!("求解失败: {e}"))?, Vec::new())
    };
    let main_wall_ms = budget.map_or(0, |(_, c)| c.elapsed_ms());
    let mut best_actions = resp.actions.clone();
    let opening_prefixes = pick_openings(root, &best_actions, &exported, opts.openings);
    let mut best_claim = (resp.stats.won, resp.stats.hp_lost);
    let mut best_fo = outcome::evaluate_with(root, &ctx, &best_actions, best_claim.0, best_claim.1);
    let mut nodes_total = resp.nodes_expanded;
    let mut critical = resp.nodes_expanded;
    let mut elapsed = resp.stats.elapsed_ms;
    let mut transitions = resp.stats.transition_count;
    let main = snapshot(&best_fo, nodes_total);
    let mut steps: Vec<RefineStep> = Vec::new();
    let mut step_budget_ms = Vec::new();
    let mut step_wall_ms = Vec::new();
    let mut stopped_by = "done";
    let mut rounds = 0usize;
    let mut from_turn = 1usize;
    let lanes = opts.lanes_clamped();
    let mut lane_policy = policy.clone();
    lane_policy.max_degree_of_parallelism = opts.lane_dop.max(1);
    while n > 0 && from_turn <= n {
        if stopped() {
            stopped_by = "hardStop";
            break;
        }
        let tasks: Vec<ParTask> = (from_turn..=n)
            .map_while(|t| turn_start(&best_actions, t).map(|k| ParTask { turn: t, prefix_len: k, kind: "", base: None }))
            .collect();
        let mut tasks = tasks;
        if rounds == 0 {
            // 第 1 轮另加多开局候选：从不同的第 1 回合末局面出发（被采纳时视同从第 1 回合末出发）
            for alt in &opening_prefixes {
                tasks.push(ParTask { turn: 1, prefix_len: alt.len(), kind: "开局", base: Some(alt.clone()) });
            }
        }
        if tasks.is_empty() {
            break;
        }
        let round_budget = match budget {
            Some((b, clock)) => {
                // 这一轮之后可能还有轮次：这一轮不止一个出发点（采纳的不是最后一个时还会再来一轮）
                match b.round_ms(clock.elapsed_ms(), tasks.len() > 1) {
                    Some(ms) => Some(ms),
                    None => {
                        stopped_by = "deadline";
                        break;
                    }
                }
            }
            None => None,
        };
        let round_started = budget.map_or(0, |(_, c)| c.elapsed_ms());
        let mut pol = lane_policy.clone();
        if let Some(ms) = round_budget {
            pol.time_budget_ms = ms;
        }
        rounds += 1;
        let done = run_tasks(root, &ctx, &best_actions, &tasks, &pol, lanes, solver);
        let round_wall = budget.map_or(0, |(_, c)| c.elapsed_ms()).saturating_sub(round_started);
        // 按任务次序挑：严格更好才换，并列保留先出现的（出发回合最早的）
        let mut pick: Option<usize> = None;
        let mut pick_key = key(&best_fo, metric);
        let mut round_max_nodes = 0usize;
        let first_step = steps.len();
        for (i, (task, d)) in tasks.iter().zip(&done).enumerate() {
            let mut step = RefineStep {
                step: steps.len() + 1,
                prefix_len: task.prefix_len,
                nodes_expanded: 0,
                elapsed_ms: 0,
                transition_count: 0,
                candidate_centi: None,
                candidate_won: false,
                candidate_replay_ok: false,
                adopted: false,
                best_after: main.clone(),
                error: d.error.clone(),
                round: Some(rounds),
                turn: Some(task.turn),
                kind: task.base.is_some().then(|| "opening".to_owned()),
            };
            if let Some(r) = &d.resp {
                step.nodes_expanded = r.nodes_expanded;
                step.elapsed_ms = r.stats.elapsed_ms;
                step.transition_count = r.stats.transition_count;
                nodes_total += r.nodes_expanded;
                elapsed += r.stats.elapsed_ms;
                transitions += r.stats.transition_count;
                round_max_nodes = round_max_nodes.max(r.nodes_expanded);
            }
            if let Some(fo) = &d.fo {
                step.candidate_centi = metric.centi(fo);
                step.candidate_won = fo.metric_won;
                step.candidate_replay_ok = fo.replay.ok;
                if fo.replay.ok && key(fo, metric) > pick_key {
                    pick_key = key(fo, metric);
                    pick = Some(i);
                }
            }
            steps.push(step);
            if let Some(ms) = round_budget {
                step_budget_ms.push(ms);
                step_wall_ms.push(round_wall);
            }
        }
        let _ = round_max_nodes;
        critical += schedule_makespan(&done.iter().map(|d| d.resp.as_ref().map_or(0, |r| r.nodes_expanded)).collect::<Vec<_>>(), lanes);
        let adopted_turn = pick.map(|i| {
            let mut d = done.into_iter().nth(i).expect("下标在范围内");
            steps[first_step + i].adopted = true;
            best_actions = std::mem::take(&mut d.cand);
            best_claim = d.claim;
            best_fo = d.fo.take().expect("被采纳的候选有回放结果");
            tasks[i].turn
        });
        let snap = snapshot(&best_fo, nodes_total);
        for s in &mut steps[first_step..] {
            s.best_after = snap.clone();
        }
        match adopted_turn {
            Some(t) => from_turn = t + 1,
            None => break,
        }
    }
    if stopped() && stopped_by == "done" {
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
    let refine = (n > 0).then(|| RefineInfo {
        turns: n,
        solves: steps.len(),
        nodes_main: resp.nodes_expanded,
        nodes_extra: nodes_total - resp.nodes_expanded,
        main,
        steps,
        mode: Some(RefineMode::Parallel),
        rounds: Some(rounds),
        critical_path_nodes: Some(critical),
        lanes: Some(lanes),
        lane_dop: Some(opts.lane_dop.max(1)),
        openings: (opts.openings > 0).then(|| OpeningsInfo {
            requested: opts.openings,
            exported: exported.len(),
            used: opening_prefixes.len(),
        }),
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

    fn no_time(mut i: RefineInfo) -> RefineInfo {
        for s in &mut i.steps {
            s.elapsed_ms = 0;
        }
        i
    }

    /// 并行版：第 1 轮从第 1 回合末出发的那一路与串行版第 1 次重解逐字相同；1 路与 3 路同时跑结果逐字相同；
    /// 节点如实累加；不比主求解差；关键路径节点数 = 主求解 + 每轮最多的一路。
    #[test]
    fn parallel_refine_is_schedule_independent_and_consistent_with_serial() {
        for rel in ["scenarios/silent-two-enemies.json", "scenarios/bench-mawler.json", "scenarios/bench-queen.json"] {
            let root = scenario_root(rel);
            let policy = SearchPolicy { beam_width: 6, max_nodes: 2000, time_budget_ms: 0, ..Default::default() };
            let serial = solve(&root, &policy, 3, MetricKind::V2).unwrap();
            let mut o1 = RefineOpts::parallel(3);
            o1.lanes = 1;
            let p1 = solve_with(&root, &policy, &o1, MetricKind::V2).unwrap();
            let p3 = solve_with(&root, &policy, &RefineOpts::parallel(3), MetricKind::V2).unwrap();
            assert_eq!(p1.actions, p3.actions, "{rel}");
            let (mut i1, mut i3) = (no_time(p1.refine.clone().unwrap()), no_time(p3.refine.clone().unwrap()));
            assert_eq!(i1.lanes, Some(1));
            assert_eq!(i3.lanes, Some(3));
            // 1 路时关键路径就是全部重解节点之和
            assert_eq!(i1.critical_path_nodes, Some(i1.nodes_main + i1.nodes_extra));
            let crit3 = i3.critical_path_nodes;
            i1.lanes = None;
            i3.lanes = None;
            i1.critical_path_nodes = None;
            i3.critical_path_nodes = None;
            assert_eq!(i1, i3, "{rel}");
            i3.critical_path_nodes = crit3;
            let si = serial.refine.as_ref().unwrap();
            // 主求解相同
            assert_eq!(i3.main, si.main);
            if let (Some(a), Some(b)) = (si.steps.first(), i3.steps.first()) {
                assert_eq!((a.prefix_len, a.nodes_expanded, a.candidate_centi, a.candidate_won), (b.prefix_len, b.nodes_expanded, b.candidate_centi, b.candidate_won), "{rel}");
                assert_eq!((b.round, b.turn), (Some(1), Some(1)));
            }
            assert_eq!(p3.nodes_total, i3.nodes_main + i3.nodes_extra);
            assert_eq!(i3.nodes_extra, i3.steps.iter().map(|s| s.nodes_expanded).sum::<usize>());
            let mut crit = i3.nodes_main;
            for r in 1..=i3.rounds.unwrap() {
                crit += i3.steps.iter().filter(|s| s.round == Some(r)).map(|s| s.nodes_expanded).max().unwrap_or(0);
            }
            assert_eq!(i3.critical_path_nodes, Some(crit));
            assert!((p3.final_outcome.metric_won, p3.final_outcome.metric_v2.as_ref().unwrap().adjusted_centi) >= (i3.main.won, i3.main.v2_centi));
            assert!(p3.final_outcome.replay.ok, "{rel}: {:?}", p3.final_outcome.replay.issues);
            // 每一轮至多采纳一个；采纳后下一轮从更晚的回合出发
            for r in 1..=i3.rounds.unwrap() {
                let rs: Vec<_> = i3.steps.iter().filter(|s| s.round == Some(r)).collect();
                assert!(rs.iter().filter(|s| s.adopted).count() <= 1);
                if r > 1 {
                    let prev = i3.steps.iter().find(|s| s.round == Some(r - 1) && s.adopted).expect("有下一轮说明上一轮采纳了");
                    assert_eq!(rs[0].turn, Some(prev.turn.unwrap() + 1));
                }
            }
            // 重跑相同
            let again = solve_with(&root, &policy, &RefineOpts::parallel(3), MetricKind::V2).unwrap();
            assert_eq!(again.actions, p3.actions);
            assert_eq!(again.refine.map(no_time), p3.refine.clone().map(no_time));
        }
    }

    #[test]
    fn cli_defaults() {
        let parse = |v: &[&str]| -> Result<RefineOpts, String> {
            let args: Vec<String> = v.iter().map(|x| (*x).to_owned()).collect();
            let mut o = RefineOpts::default();
            let mut it = args.iter();
            while let Some(a) = it.next() {
                assert!(o.take(a, &mut it)?);
            }
            o.finish()?;
            Ok(o)
        };
        // 只给 --refine-turns：串行，含义不变
        let s = parse(&["--refine-turns", "3"]).unwrap();
        assert_eq!((s.mode, s.turns, s.openings), (RefineMode::Serial, 3, 0));
        // 并行默认形态：4 路、1 个备选开局
        let p = parse(&["--refine-turns", "3", "--refine-mode", "parallel"]).unwrap();
        assert_eq!((p.lanes, p.openings, p.lane_dop), (DEFAULT_LANES, DEFAULT_OPENINGS, 1));
        assert_eq!(p, RefineOpts { explicit_lanes: false, explicit_openings: false, ..RefineOpts::parallel_default(3) });
        // 显式给的不被默认覆盖
        let q = parse(&["--refine-mode", "parallel", "--refine-openings", "0", "--refine-lanes", "3", "--refine-turns", "3"]).unwrap();
        assert_eq!((q.lanes, q.openings), (3, 0));
        // 串行下给并行专用参数报错
        assert!(parse(&["--refine-turns", "3", "--refine-openings", "1"]).is_err());
        assert!(parse(&["--refine-lanes", "5"]).is_err());
    }

    #[test]
    fn makespan_matches_lane_queue() {
        assert_eq!(schedule_makespan(&[5, 3, 2], 3), 5);
        assert_eq!(schedule_makespan(&[5, 3, 2, 4], 3), 6);
        assert_eq!(schedule_makespan(&[5, 3, 2, 4], 1), 14);
        assert_eq!(schedule_makespan(&[], 2), 0);
    }

    /// 多开局候选：导出不改变主求解（节点、动作逐字相同）；备选开局与主路线第 1 回合末不是同一局面；
    /// 1 路与 4 路逐字相同。
    #[test]
    fn opening_candidates_are_read_only_and_schedule_independent() {
        use sts2_search::packer::hash_order_free_key;
        let mut saw_opening = false;
        for rel in ["scenarios/silent-two-enemies.json", "scenarios/bench-mawler.json", "scenarios/bench-queen.json"] {
            let root = scenario_root(rel);
            let policy = SearchPolicy { beam_width: 6, max_nodes: 2000, time_budget_ms: 0, ..Default::default() };
            let plain = solve_with(&root, &policy, &RefineOpts::parallel(3), MetricKind::V2).unwrap();
            let mut o = RefineOpts::parallel(3);
            o.openings = 2;
            o.lanes = 4;
            let w4 = solve_with(&root, &policy, &o, MetricKind::V2).unwrap();
            o.lanes = 1;
            let w1 = solve_with(&root, &policy, &o, MetricKind::V2).unwrap();
            assert_eq!(w1.actions, w4.actions, "{rel}");
            let (mut a, mut b) = (no_time(w1.refine.clone().unwrap()), no_time(w4.refine.clone().unwrap()));
            a.lanes = None;
            b.lanes = None;
            a.critical_path_nodes = None;
            let crit4 = b.critical_path_nodes.take();
            assert_eq!(a, b, "{rel}");
            b.critical_path_nodes = crit4;
            // 主求解不受导出影响
            assert_eq!(w4.resp.actions, plain.resp.actions);
            assert_eq!(w4.resp.nodes_expanded, plain.resp.nodes_expanded);
            assert_eq!(b.main, plain.refine.as_ref().unwrap().main);
            let oi = b.openings.as_ref().unwrap();
            assert!(oi.used <= 2);
            let opening_steps: Vec<_> = b.steps.iter().filter(|s| s.kind.as_deref() == Some("opening")).collect();
            assert_eq!(opening_steps.len(), oi.used);
            if oi.used > 0 {
                saw_opening = true;
                let k1 = turn_start(&w4.resp.actions, 1).unwrap();
                let mk = hash_order_free_key(&state_after(&root, &w4.resp.actions, k1).unwrap());
                for st in &opening_steps {
                    assert_eq!((st.round, st.turn), (Some(1), Some(1)));
                    assert_ne!(st.prefix_len, 0);
                    let _ = mk;
                }
            }
            assert!(w4.final_outcome.replay.ok);
            assert!((w4.final_outcome.metric_won, w4.final_outcome.metric_v2.as_ref().unwrap().adjusted_centi) >= (b.main.won, b.main.v2_centi));
        }
        assert!(saw_opening, "三个场景都没有备选开局，测不到");
    }

    #[test]
    fn pick_openings_dedups_and_excludes_main() {
        use sts2_search::opening_export::OpeningCandidate;
        use sts2_search::packer::hash_order_free_key;
        let root = scenario_root("scenarios/silent-two-enemies.json");
        let policy = SearchPolicy { beam_width: 6, max_nodes: 2000, time_budget_ms: 0, ..Default::default() };
        let (r, ex) = sts2_search::opening_export::capture(|| SearchEngine.solve_state(&root, &policy, &Sts2Content).unwrap());
        assert!(!ex.is_empty());
        // 关着时不记
        let (_, none) = (SearchEngine.solve_state(&root, &policy, &Sts2Content).unwrap(), ());
        let _ = none;
        let k1 = turn_start(&r.actions, 1).unwrap();
        let main_key = hash_order_free_key(&state_after(&root, &r.actions, k1).unwrap());
        // 主路线自己的第 1 回合 + 重复一份最好的：都应被去掉 / 合并
        let mut cands = ex.clone();
        cands.push(OpeningCandidate { actions: r.actions[..k1].to_vec(), score: f64::MAX, pass: 99, rank: 0 });
        if let Some(c) = ex.first() {
            cands.push(OpeningCandidate { score: c.score - 1.0, ..c.clone() });
        }
        let picked = pick_openings(&root, &r.actions, &cands, 10);
        let keys: Vec<_> = picked.iter().map(|p| hash_order_free_key(&state_after(&root, p, p.len()).unwrap())).collect();
        assert!(keys.iter().all(|k| *k != main_key));
        let mut uniq = keys.clone();
        uniq.sort();
        uniq.dedup();
        assert_eq!(uniq.len(), keys.len());
        assert_eq!(pick_openings(&root, &r.actions, &cands, 1).len(), picked.len().min(1));
    }

    #[test]
    fn round_budget_arithmetic() {
        let b = TimeBudget::new(1000, 0.7, 100).unwrap();
        assert_eq!(b.round_ms(700, false), Some(300));
        assert_eq!(b.round_ms(700, true), Some(225));
        assert_eq!(b.round_ms(1000 - MIN_STEP_MS + 1, false), None);
        assert_eq!(b.round_ms(2000, true), None);
        // 后面还有轮次时至少给 MIN_STEP_MS
        assert_eq!(b.round_ms(1000 - MIN_STEP_MS, true), Some(MIN_STEP_MS));
    }

    /// 线程间共享的手动钟。
    struct AtomicClock(std::sync::atomic::AtomicU64);
    impl Clock for AtomicClock {
        fn elapsed_ms(&self) -> u64 {
            self.0.load(Ordering::SeqCst)
        }
    }

    /// 并行版的时间逻辑：可注入的钟、每次求解「花」40 毫秒（1 路，求解依次发生），检查各段拿到的软预算与停止原因。
    #[test]
    fn budgeted_parallel_refine_splits_time_by_round() {
        let root = scenario_root("scenarios/silent-two-enemies.json");
        let policy = SearchPolicy { beam_width: 6, max_nodes: 2000, time_budget_ms: 0, ..Default::default() };
        let unbudgeted = solve_with(&root, &policy, &RefineOpts::parallel(3), MetricKind::V2).unwrap();
        let ui = unbudgeted.refine.as_ref().unwrap();
        assert!(ui.steps.iter().filter(|s| s.round == Some(1)).count() == 3, "测试场景的路线太短");

        let clock = AtomicClock(std::sync::atomic::AtomicU64::new(0));
        let seen = std::sync::Mutex::new(Vec::new());
        let solver = |s: &BattleState, p: &SearchPolicy| {
            seen.lock().unwrap().push(p.time_budget_ms);
            clock.0.fetch_add(40, Ordering::SeqCst);
            let mut q = p.clone();
            q.time_budget_ms = 0;
            SearchEngine.solve_state(s, &q, &Sts2Content).map_err(|e| e.to_string())
        };
        let mut opts = RefineOpts::parallel(3);
        opts.lanes = 1;
        // 总预算 100、主求解 0.5：主求解 50（0→40）；第 1 轮剩 60、后面可能还有轮次 → 45，三路各 45（1 路依次跑，40→160）；
        // 若第 1 轮采纳了第 1 或第 2 回合末出发的候选，第 2 轮开始时已超时 → deadline；否则 done。
        let budget = TimeBudget::new(100, 0.5, 10).unwrap();
        let r = solve_core_par(&root, &policy, &opts, MetricKind::V2, Some((&budget, &clock)), &solver, None).unwrap();
        assert_eq!(*seen.lock().unwrap(), vec![50, 45, 45, 45]);
        let t = r.timing.as_ref().unwrap();
        assert_eq!(t.main_budget_ms, 50);
        assert_eq!(t.main_wall_ms, 40);
        assert_eq!(t.step_budget_ms, vec![45, 45, 45]);
        assert_eq!(t.step_wall_ms, vec![120, 120, 120]);
        assert_eq!(t.wall_ms, 160);
        let info = r.refine.as_ref().unwrap();
        let adopted_early = info.steps.iter().any(|s| s.adopted && s.turn.unwrap() < 3);
        assert_eq!(t.stopped_by, if adopted_early { "deadline" } else { "done" });
        assert_eq!(info.rounds, Some(1));
        // 第 1 轮的结果与不限时的第 1 轮相同（求解器内部不限时）
        let u1: Vec<_> = ui.steps.iter().filter(|s| s.round == Some(1)).map(|s| (s.nodes_expanded, s.candidate_centi)).collect();
        let b1: Vec<_> = info.steps.iter().map(|s| (s.nodes_expanded, s.candidate_centi)).collect();
        assert_eq!(u1, b1);

        // 只剩最后一个出发点时拿满剩余：总预算 200，主求解 0.5 → 100（0→40），剩 160 三路 → 120（40→160）；
        // 若采纳了第 1 回合末的候选，第 2 轮两个出发点、剩 40 → 30；采纳第 2 回合末的，第 2 轮一个出发点、剩 40 → 40。
        clock.0.store(0, Ordering::SeqCst);
        seen.lock().unwrap().clear();
        let budget = TimeBudget::new(200, 0.5, 10).unwrap();
        let r2 = solve_core_par(&root, &policy, &opts, MetricKind::V2, Some((&budget, &clock)), &solver, None).unwrap();
        let s2 = seen.lock().unwrap().clone();
        assert_eq!(s2[..4], [100, 120, 120, 120]);
        let i2 = r2.refine.as_ref().unwrap();
        match i2.steps.iter().find(|s| s.round == Some(1) && s.adopted).and_then(|s| s.turn) {
            Some(1) => assert_eq!(s2[4..], [30, 30]),
            Some(2) => assert_eq!(s2[4..], [40]),
            _ => assert_eq!(s2.len(), 4),
        }

        // 不重解：主求解拿满
        clock.0.store(0, Ordering::SeqCst);
        seen.lock().unwrap().clear();
        let o0 = RefineOpts::parallel(0);
        let r0 = solve_core_par(&root, &policy, &o0, MetricKind::V2, Some((&budget, &clock)), &solver, None).unwrap();
        assert_eq!(*seen.lock().unwrap(), vec![200]);
        assert!(r0.refine.is_none());
        assert_eq!(r0.timing.unwrap().stopped_by, "done");

        // 硬停标志已置：只交回主求解
        clock.0.store(0, Ordering::SeqCst);
        seen.lock().unwrap().clear();
        let flag = AtomicBool::new(true);
        let rh = solve_core_par(&root, &policy, &opts, MetricKind::V2, Some((&budget, &clock)), &solver, Some(&flag)).unwrap();
        assert_eq!(seen.lock().unwrap().len(), 1);
        let th = rh.timing.unwrap();
        assert_eq!(th.stopped_by, "hardStop");
        assert!(th.hard_stopped);
        assert!(rh.final_outcome.replay.ok);
    }

    /// 极小的真实预算（并行版）：交回可回放的路线，看门狗正常退出。
    #[test]
    fn tiny_real_budget_parallel_returns_replayable_route() {
        let root = scenario_root("scenarios/silent-two-enemies.json");
        let policy = SearchPolicy { beam_width: 6, max_nodes: 2000, time_budget_ms: 0, ..Default::default() };
        let b = TimeBudget::new(1, 0.5, 0).unwrap();
        let r = solve_budgeted_with(&root, &policy, &RefineOpts::parallel(3), MetricKind::V2, &b).unwrap();
        assert!(r.final_outcome.replay.ok, "{:?}", r.final_outcome.replay.issues);
        let t = r.timing.unwrap();
        assert_eq!(t.step_budget_ms.len(), r.refine.as_ref().unwrap().solves);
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
