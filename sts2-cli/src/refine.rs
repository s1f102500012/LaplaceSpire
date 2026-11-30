//! 「逐回合重解」精修：求解得到路线后，沿当前最好的路线依次在第 2、3、…、N+1 回合开头把前缀定住，
//! 从那个状态用同一策略重新求解，「前缀 + 新后缀」在进程内从根整条回放验证，按口径（v2 默认口径，
//! 胜负优先）严格更好才换成新路线；之后沿新路线继续往后重解。
//!
//! - 中途状态由根状态克隆后逐个执行动作得到，不经过导出/导入。
//! - 重解时回合上限扣掉前缀已过的回合数，总回合上限不变（搜索的回合上限是相对起点的）。
//! - 第 t 步只依赖前 t−1 步的结果，所以 N = 5 的记录（`steps[i].best_after`）就是 N = 1…4 各自的结果，
//!   不用重跑；结果确定、可复现（不限时、并行度 1 时）。
//! - 额外展开的节点数、耗时、转移数都计入合计。

use serde::{Deserialize, Serialize};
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
pub fn solve(root: &BattleState, policy: &SearchPolicy, refine_turns: usize, metric: MetricKind) -> Result<Solved, String> {
    let ctx = MetricCtx::new(root, policy);
    let root_lost = root.player.cumulative_hp_lost;
    let resp = SearchEngine.solve_state(root, policy, &Sts2Content).map_err(|e| format!("求解失败: {e}"))?;
    let mut best_actions = resp.actions.clone();
    let mut best_claim = (resp.stats.won, resp.stats.hp_lost - root_lost);
    let mut best_fo = outcome::evaluate_with(root, &ctx, &best_actions, best_claim.0, best_claim.1);
    let mut nodes_total = resp.nodes_expanded;
    let mut elapsed = resp.stats.elapsed_ms;
    let mut transitions = resp.stats.transition_count;
    let main = snapshot(&best_fo, nodes_total);
    let mut steps = Vec::new();
    for t in 1..=refine_turns {
        let Some(k) = turn_start(&best_actions, t) else { break };
        let s = match state_after(root, &best_actions, k) {
            Ok(s) => s,
            Err(_) => break,
        };
        let mut pol = policy.clone();
        let elapsed_turns = s.player.turn_number - root.player.turn_number;
        pol.max_turns = (policy.max_turns - elapsed_turns).max(1);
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
        let solved = SearchEngine.solve_state(&s, &pol, &Sts2Content);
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
    }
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
