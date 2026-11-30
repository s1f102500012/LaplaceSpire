//! 终局结果：求解后在进程内从同一个根状态把动作序列走一遍，取终局生命与用药瓶数。
//!
//! 指标口径与 `tools/reference.py` 开头的常量和 `metric()` 一致，要改口径两边一起改：
//! - 终局生命：打赢时为战斗结束瞬间玩家的当前生命；没打赢记 0。
//! - 用药瓶数：max(UsePotion 条数, 开战与终局药水栏的净减少数)。
//! - 折算终局生命：打赢时 = 终局生命 − [`POTION_HP_COST`] × 用药瓶数；
//!   没打赢 = −[`POTION_HP_COST`] × 开战时持有的药水瓶数。
//!
//! 进程内回放不经过导出/导入，根状态上的待选项（`pending`）原样保留，开局带待选项的根也能走通。

use serde::{Deserialize, Serialize};
use smallvec::SmallVec;
use sts2_content::Sts2Content;
use sts2_kernel::{BattleState, CardHandle, CombatEngine, CreatureHandle, KernelError, StepOutcome};
use sts2_search::PlannedAction;

/// 每多用一瓶药折算的生命（上游社区口径）。Rust 侧唯一的定义处。
pub const POTION_HP_COST: i32 = 9;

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

/// 从 `root`（求解用的同一个根）回放 `actions`，与搜索声称的 `claimed_won` / `claimed_hp_lost` 核对。
pub fn evaluate(root: &BattleState, actions: &[PlannedAction], claimed_won: bool, claimed_hp_lost: i32) -> FinalOutcome {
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
        return FinalOutcome {
            metric_won: won,
            final_hp,
            potions_used: use_potion_actions,
            potions_held_at_start: start_potions,
            adjusted_final_hp: adj,
            final_hp_source: "lowerBoundFromHpLost".to_owned(),
            replay,
        };
    }
    let potions_used = use_potion_actions.max(consumed);
    let (final_hp, adj) = metric(replay_won, state.player.current_hp, potions_used, start_potions);
    FinalOutcome {
        metric_won: replay_won,
        final_hp,
        potions_used,
        potions_held_at_start: start_potions,
        adjusted_final_hp: adj,
        final_hp_source: "replay".to_owned(),
        replay,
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
    fn replays_root_with_pending_choice_in_process() {
        // 开局停在赌博筹码的选牌上：导出再导入会丢掉 pending，进程内回放则能走通。
        let root = scenario_root("corpus/community/scenarios/q003-o006-regent-soul-nexus-elite.json");
        assert!(root.pending.is_some());
        let resp = solve(&root);
        assert!(matches!(resp.actions.first(), Some(PlannedAction::TurnSetup { .. })));
        let f = evaluate(&root, &resp.actions, resp.stats.won, resp.stats.hp_lost);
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
        let ok = evaluate(&root, &resp.actions, true, resp.stats.hp_lost);
        assert!(ok.replay.ok, "{:?}", ok.replay.issues);
        assert_eq!(ok.final_hp, root.player.current_hp - resp.stats.hp_lost);
        // 去掉最后一个动作：没打完，与「胜」不一致
        let cut = evaluate(&root, &resp.actions[..resp.actions.len() - 1], true, resp.stats.hp_lost);
        assert!(!cut.replay.ok && !cut.replay.matches_search);
        assert!(!cut.metric_won);
        assert_eq!(cut.adjusted_final_hp, -POTION_HP_COST * cut.potions_held_at_start);
        // 打一张不存在的牌：走不通，退回下界估计
        let bogus = [PlannedAction::PlayCard { card_handle: 9999, target_handle: None, choices: None }];
        let b = evaluate(&root, &bogus, true, 5);
        assert_eq!(b.final_hp_source, "lowerBoundFromHpLost");
        assert_eq!(b.final_hp, root.player.current_hp - 5);
    }
}
