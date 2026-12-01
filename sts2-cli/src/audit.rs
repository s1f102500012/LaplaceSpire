//! `sts2 audit-divergence`：关键分歧步审计。
//!
//! 给定根状态、被审策略 C 与一条参照路线 A（长度 n），对前缀长度 k 在进程内从根走完 A 的前 k 步得到
//! S_k，再从 S_k 用 C 求解，「前缀 + 求解出的后缀」整条从根回放，取折算终局生命 f(k)（口径同
//! `outcome.rs`）。f(0) 是 C 自己的结果，f(n) 是参照的结果。先在每个回合边界算 f，再在「第一次达到」
//! 与「此后始终保持」所在的回合内部逐动作细化。关键分歧步 k* = 曲线上第一个 f(k) ≥ f(n) − 容差、
//! 而 f(k−1) 没达到的 k：参照路线的第 k* 个动作是搜索自己做不出来、做了之后就能追上的那一步。
//!
//! 从中途状态求解全程在进程内：S_k 是根状态的克隆一步步执行出来的，不经过导出/导入，待选项、
//! 柄号计数、幕序号都原样保留。求解时 maxTurns 减去前缀已过的回合数，保持与从根求解相同的总回合上限。

use serde::Serialize;
use std::collections::BTreeMap;
use sts2_content::Sts2Content;
use sts2_kernel::{BattleState, CardHandle, ContentDispatcher, StepOutcome};
use sts2_search::{PlannedAction, SearchEngine, SearchPolicy};
use sts2_types::{CardType, CombatSide};

use crate::outcome::{self, MetricKind, POTION_HP_COST};

pub const USAGE: &str = "\
用法:
  sts2 audit-divergence <scenario.json|root.json> --reference <参照.json> [--name 根名]
                        [--policy <策略.json>] [--beam N] [--nodes N] [--dop N]
                        [--tolerance N] [--no-refine] [--metric v2|v2-literal|v1] [--json-out <结果.json>]

  被审策略 C = 基准策略（默认值，但 timeBudgetMs = 0）+ --policy 文件 + 命令行覆盖，规则同 bench。
  --reference   参照动作序列的来源：tools/reference.py 的参照表（取 roots[].best.actions）或
                sts2 bench 的结果（取 roots[].actions），按 --name 找根（默认取场景文件名去掉 .json）
  --tolerance N f(k) ≥ 参照折算终局生命 − N 即算「达到参照」，默认 0
  --no-refine   只在回合边界算 f(k)，不在关键回合内逐动作细化
  --metric M    f(k) 用的口径，默认 v2（见 sts2 compare --help）；曲线分析内部按 centi 计，
                JSON 里的 f 值（referenceAdjustedFinalHp、regret、bestF、fBefore/fAt）为点生命（可带小数）。
                「短期更亏」仍按 v1 的每瓶 9 点估计
  --json-out F  写出机器可读结果

  输出：回合边界（及细化）曲线 f(k)、第一次达到与此后始终保持的位置、关键分歧步的局面摘要、
  参照与搜索在那一步的动作、两条路线在该回合内的出牌差别与回合结束时的生命/格挡/敌人生命。
";

/// 「明显不单调」：曲线上后一个点比前面某点低这么多以上。
pub const NONMONOTONE_DROP: i32 = 5;

// ---------------------------------------------------------------- 纯逻辑：曲线分析

#[derive(Clone, Debug, PartialEq, Eq, Serialize)]
#[serde(rename_all = "camelCase")]
pub struct CurveAnalysis {
    pub target: i32,
    /// 第一个达到 target 的 k。
    pub first_reach: usize,
    /// 最小的 k，使得所有已算的 k' ≥ k 都达到 target。
    pub stay_from: usize,
    /// 第一次达到之前，f 创出（高于 f(0) 的）新高、但还没达到 target 的次数：部分追回。
    pub partial_gains: usize,
    /// 曲线上「后面的点比前面某点低」的最大落差（≥0）。
    pub max_drop: i32,
    /// `oneStep`（一步追上并保持）/ `multiStep`（之前有部分追回）/ `reachThenDrop`（达到后又掉下去）。
    pub shape: &'static str,
    pub non_monotone: bool,
}

/// `points` 按 k 升序、k 不重复；最后一个点应是 k = n（参照本身）。f 的单位是点生命。
#[cfg(test)]
pub fn analyze(points: &[(usize, i32)], target: i32) -> CurveAnalysis {
    analyze_scaled(points, target, NONMONOTONE_DROP)
}

/// 同 [`analyze`]，f 用任意单位（如 centi），「明显不单调」的落差阈值按同一单位给。
pub fn analyze_scaled(points: &[(usize, i32)], target: i32, nonmonotone_drop: i32) -> CurveAnalysis {
    assert!(!points.is_empty());
    let reach = |f: i32| f >= target;
    let first_idx = points.iter().position(|&(_, f)| reach(f)).unwrap_or(points.len() - 1);
    let mut stay_idx = points.len() - 1;
    while stay_idx > 0 && reach(points[stay_idx - 1].1) {
        stay_idx -= 1;
    }
    if !reach(points[points.len() - 1].1) {
        // 参照自己都没达到（容差为负之类）：退化为最后一点
        stay_idx = points.len() - 1;
    }
    let mut best = points[0].1;
    let mut partial = 0;
    for &(_, f) in &points[1..first_idx.max(1)] {
        if f > best {
            partial += 1;
            best = f;
        }
    }
    let mut running_max = i32::MIN;
    let mut max_drop = 0;
    for &(_, f) in points {
        if running_max != i32::MIN {
            max_drop = max_drop.max(running_max - f);
        }
        running_max = running_max.max(f);
    }
    let shape = if stay_idx != first_idx {
        "reachThenDrop"
    } else if partial > 0 {
        "multiStep"
    } else {
        "oneStep"
    };
    CurveAnalysis {
        target,
        first_reach: points[first_idx].0,
        stay_from: points[stay_idx].0,
        partial_gains: partial,
        max_drop,
        shape,
        non_monotone: max_drop >= nonmonotone_drop,
    }
}

/// 回合边界 `bounds`（升序，含 0 与 n）上分析出的位置落在边界 b_j 上时，要细化的开区间
/// (b_{j−1}, b_j) 里的前缀长度。first_reach 与 stay_from 各一段，去重。
pub fn refine_ks(bounds: &[usize], a: &CurveAnalysis) -> Vec<usize> {
    let mut out = Vec::new();
    for pos in [a.first_reach, a.stay_from] {
        if let Some(j) = bounds.iter().position(|&b| b == pos) {
            if j > 0 {
                for k in bounds[j - 1] + 1..bounds[j] {
                    if !out.contains(&k) {
                        out.push(k);
                    }
                }
            }
        }
    }
    out.sort_unstable();
    out
}

/// 动作序列的回合边界：0、每个 EndTurn 之后、n。
pub fn turn_bounds(kinds_is_end_turn: &[bool]) -> Vec<usize> {
    let n = kinds_is_end_turn.len();
    let mut b = vec![0];
    for (i, &e) in kinds_is_end_turn.iter().enumerate() {
        if e && i + 1 < n {
            b.push(i + 1);
        }
    }
    if n > 0 {
        b.push(n);
    }
    b
}

// ---------------------------------------------------------------- 归类（启发式，基于事实）

#[derive(Clone, Debug, Default, Serialize)]
#[serde(rename_all = "camelCase")]
pub struct ActionFacts {
    /// PlayCard / UsePotion / EndTurn / TurnSetup
    pub kind: String,
    pub text: String,
    /// 牌名（含 + 号）或药水名
    pub item: Option<String>,
    pub card_type: Option<String>,
    pub target: Option<i32>,
    pub choices: Option<Vec<Vec<usize>>>,
    /// 有选择时：这一步里位置或升级等级变了的其它牌（「牌名: 原牌堆→新牌堆」），以及新生成的牌。
    pub choice_effect: Vec<String>,
}

#[derive(Clone, Debug, Default, Serialize)]
#[serde(rename_all = "camelCase")]
pub struct TurnSummary {
    /// 该回合打出的牌（按顺序）
    pub cards: Vec<String>,
    pub potions: Vec<String>,
    /// 该回合内战斗结束（打赢或输）
    pub combat_ended: bool,
    /// 结束回合前一刻
    pub hp_before_end: i32,
    pub block_before_end: i32,
    pub enemy_hp_before_end: i32,
    /// 敌人回合之后（下回合开始）
    pub hp_after: i32,
    pub enemy_hp_after: i32,
    /// 到该回合结束为止累计用药瓶数
    pub potions_so_far: i32,
    /// hp_after − 9 × 累计用药
    pub adjusted_after: i32,
}

pub fn classify(r: &ActionFacts, s: &ActionFacts, rt: &TurnSummary, st: &TurnSummary) -> &'static str {
    if r.kind == s.kind && r.text == s.text && r.choice_effect == s.choice_effect {
        // 描述（牌名含升级与附魔、目标、选择及其效果）完全相同：分歧来自后续求解，不是这一步的决策
        return "等价动作：后续求解不稳定";
    }
    if r.kind == "EndTurn" && s.kind == "EndTurn" {
        return "选牌类决策";
    }
    let rp = r.kind == "UsePotion";
    let sp = s.kind == "UsePotion";
    if rp && !sp {
        return "用药时机：参照此时用药";
    }
    if sp && !rp {
        return "用药时机：搜索此时用药";
    }
    if rp && sp {
        if r.item != s.item {
            return "用药时机：用哪瓶";
        }
        if r.target != s.target {
            return "目标选择";
        }
        if r.choices != s.choices {
            return "选牌类决策";
        }
        return "等价动作：后续求解不稳定";
    }
    if r.kind == "PlayCard" && s.kind == "PlayCard" && r.item == s.item {
        if r.target != s.target {
            return "目标选择";
        }
        if r.choices != s.choices {
            return "选牌类决策";
        }
        // 牌名含升级与附魔，仍相同即视为等价的另一张：分歧来自后续求解，不是这一步的决策
        return "等价动作：后续求解不稳定";
    }
    if r.kind == "TurnSetup" || s.kind == "TurnSetup" {
        return "选牌类决策";
    }
    if rt.potions.len() > st.potions.len() {
        return "用药时机：参照此时用药";
    }
    if rt.potions.len() < st.potions.len() {
        return "用药时机：搜索此时用药";
    }
    let mut rc = rt.cards.clone();
    let mut sc = st.cards.clone();
    rc.sort();
    sc.sort();
    if rc == sc && rt.potions.len() == st.potions.len() {
        return if r.kind == "EndTurn" || s.kind == "EndTurn" { "结束回合时机" } else { "出牌顺序" };
    }
    if r.kind == "EndTurn" {
        return "结束回合时机：参照先收手";
    }
    if s.kind == "EndTurn" {
        return "结束回合时机：搜索先收手";
    }
    let rt_ = r.card_type.as_deref();
    let st_ = s.card_type.as_deref();
    if rt_ == Some("Power") && st_ != Some("Power") {
        return "先铺能力：参照先出能力";
    }
    if st_ == Some("Power") && rt_ != Some("Power") {
        return "先铺能力：搜索先出能力";
    }
    match (rt_, st_) {
        (Some("Skill"), Some("Attack")) => "攻防取舍：参照先出技能",
        (Some("Attack"), Some("Skill")) => "攻防取舍：参照先出攻击",
        _ => "同类牌取舍",
    }
}

// ---------------------------------------------------------------- 回放与局面摘要

/// 从根依次执行动作，返回每一步之后的状态（下标 0 是根）。战斗提前结束或执行失败报错。
pub fn walk(root: &BattleState, actions: &[PlannedAction]) -> Result<Vec<BattleState>, String> {
    let mut states = Vec::with_capacity(actions.len() + 1);
    states.push(root.clone());
    let mut s = root.clone();
    for (i, a) in actions.iter().enumerate() {
        let o = outcome::apply(&mut s, a).map_err(|e| format!("第 {} 步执行失败: {e}", i + 1))?;
        if matches!(o, StepOutcome::CombatEnded { .. }) && i + 1 < actions.len() {
            return Err(format!("战斗在第 {} 步就结束了", i + 1));
        }
        states.push(s.clone());
    }
    Ok(states)
}

/// 牌名：ID、升级 +、附魔（`[附魔×层数]`）。同名不同附魔的牌能区分开。
fn card_label(state: &BattleState, c: &sts2_kernel::CardInst) -> String {
    let ench = c
        .ext_index
        .and_then(|i| state.card_extensions.get(i as usize))
        .and_then(|e| e.enchantment.as_ref())
        .map(|e| format!("[{:?}×{}]", e.id, e.amount))
        .unwrap_or_default();
    format!("{:?}{}{ench}", c.id, if c.upgrade_level > 0 { "+" } else { "" })
}

fn card_name(state: &BattleState, h: i32) -> String {
    u32::try_from(h)
        .ok()
        .and_then(|h| state.card(CardHandle(h)))
        .map(|c| card_label(state, c))
        .unwrap_or_else(|| format!("牌#{h}"))
}

fn enemy_hp_total(s: &BattleState) -> i32 {
    s.creatures
        .iter()
        .filter(|c| c.side == CombatSide::Enemy && !c.is_detached)
        .map(|c| c.current_hp.max(0))
        .sum()
}

#[derive(Clone, Debug, Serialize)]
#[serde(rename_all = "camelCase")]
pub struct StateSummary {
    pub turn: i32,
    pub hp: i32,
    pub max_hp: i32,
    pub block: i32,
    pub energy: i32,
    pub stars: i32,
    pub hand: Vec<String>,
    pub draw_count: usize,
    pub discard_count: usize,
    pub potions: Vec<String>,
    pub powers: Vec<String>,
    pub enemies: Vec<String>,
    pub pending_choice: bool,
}

fn summarize(s: &BattleState) -> StateSummary {
    let pc = s.creature(s.player.creature_handle);
    StateSummary {
        turn: s.player.turn_number,
        hp: s.player.current_hp,
        max_hp: s.player.max_hp,
        block: s.player.block,
        energy: s.player.energy,
        stars: s.player.stars,
        hand: s.player.hand.iter().map(|h| card_name(s, h.0 as i32)).collect(),
        draw_count: s.player.draw.len(),
        discard_count: s.player.discard.len(),
        potions: s.player.potion_slots.iter().flatten().map(|p| format!("{p:?}")).collect(),
        powers: pc.map(|c| c.powers.iter().map(|p| format!("{:?}×{}", p.id, p.amount)).collect()).unwrap_or_default(),
        enemies: s
            .creatures
            .iter()
            .filter(|c| c.side == CombatSide::Enemy && !c.is_detached && c.current_hp > 0)
            .map(|c| {
                let mv = c.monster.as_ref().and_then(|m| m.next_move_id.as_deref()).unwrap_or("?");
                let pw: Vec<String> = c.powers.iter().map(|p| format!("{:?}×{}", p.id, p.amount)).collect();
                format!(
                    "{}#{} {}/{} 格挡{} 意图 {mv}{}",
                    c.monster_id.map(|m| format!("{m:?}")).unwrap_or_default(),
                    c.handle.0,
                    c.current_hp,
                    c.max_hp,
                    c.block,
                    if pw.is_empty() { String::new() } else { format!(" [{}]", pw.join(" ")) }
                )
            })
            .collect(),
        pending_choice: s.pending.is_some(),
    }
}

fn facts(before: &BattleState, after: Option<&BattleState>, a: &PlannedAction) -> ActionFacts {
    let text = crate::describe_action(before, a);
    let mut f = ActionFacts { text, ..Default::default() };
    let choices = match a {
        PlannedAction::TurnSetup { choices } => {
            f.kind = "TurnSetup".into();
            choices
        }
        PlannedAction::PlayCard { card_handle, target_handle, choices } => {
            f.kind = "PlayCard".into();
            f.item = Some(card_name(before, *card_handle));
            f.card_type = u32::try_from(*card_handle)
                .ok()
                .and_then(|h| Sts2Content.card_resolved_type(before, CardHandle(h)).ok())
                .map(|t: CardType| format!("{t:?}"));
            f.target = *target_handle;
            choices
        }
        PlannedAction::UsePotion { potion_id, target_handle, choices, .. } => {
            f.kind = "UsePotion".into();
            f.item = Some(format!("{potion_id:?}"));
            f.target = *target_handle;
            choices
        }
        PlannedAction::EndTurn { choices } => {
            f.kind = "EndTurn".into();
            choices
        }
    };
    f.choices = choices.clone().filter(|c| !c.is_empty());
    if let (Some(_), Some(after)) = (&f.choices, after) {
        let played = match a {
            PlannedAction::PlayCard { card_handle, .. } => Some(*card_handle as u32),
            _ => None,
        };
        for c in &after.cards {
            if Some(c.handle.0) == played || c.removed_from_state {
                continue;
            }
            let name = card_label(after, c);
            match before.card(c.handle) {
                Some(b) if b.pile != c.pile || b.upgrade_level != c.upgrade_level => {
                    f.choice_effect.push(format!("{name}: {:?}→{:?}", b.pile, c.pile));
                }
                None => f.choice_effect.push(format!("{name}: 新生成→{:?}", c.pile)),
                _ => {}
            }
        }
    }
    f
}

/// 路线（从根的完整动作序列）在第 `turn` 回合（玩家 turn_number）里的出牌与回合末状态。
fn turn_summary(root: &BattleState, actions: &[PlannedAction], turn: i32) -> TurnSummary {
    let mut t = TurnSummary::default();
    let mut s = root.clone();
    let start_slots = s.player.potion_slots.iter().filter(|p| p.is_some()).count() as i32;
    let mut used = 0;
    for a in actions {
        let cur = s.player.turn_number;
        if cur > turn {
            break;
        }
        let before = s.clone();
        if matches!(a, PlannedAction::UsePotion { .. }) {
            used += 1;
        }
        let o = outcome::apply(&mut s, a);
        if cur == turn {
            match a {
                PlannedAction::PlayCard { card_handle, .. } => t.cards.push(card_name(&before, *card_handle)),
                PlannedAction::UsePotion { potion_id, .. } => t.potions.push(format!("{potion_id:?}")),
                PlannedAction::EndTurn { .. } => {
                    t.hp_before_end = before.player.current_hp;
                    t.block_before_end = before.player.block;
                    t.enemy_hp_before_end = enemy_hp_total(&before);
                }
                PlannedAction::TurnSetup { .. } => {}
            }
        }
        match o {
            Err(_) => break,
            Ok(StepOutcome::CombatEnded { .. }) => {
                if cur == turn {
                    t.combat_ended = true;
                    t.hp_before_end = s.player.current_hp;
                    t.block_before_end = s.player.block;
                    t.enemy_hp_before_end = enemy_hp_total(&s);
                }
                break;
            }
            Ok(_) => {}
        }
    }
    let consumed = start_slots - s.player.potion_slots.iter().filter(|p| p.is_some()).count() as i32;
    t.potions_so_far = used.max(consumed);
    t.hp_after = if s.won || s.is_in_progress { s.player.current_hp } else { 0 };
    t.enemy_hp_after = enemy_hp_total(&s);
    t.adjusted_after = t.hp_after - POTION_HP_COST * t.potions_so_far;
    t
}

// ---------------------------------------------------------------- 求解 f(k)

#[derive(Clone, Debug, Serialize)]
#[serde(rename_all = "camelCase")]
pub struct Point {
    pub k: usize,
    /// 第 k+1 个参照动作所在回合（k = n 时为最后一回合）
    pub turn: i32,
    pub refined: bool,
    pub won: bool,
    pub final_hp: i32,
    pub potions_used: i32,
    pub adjusted_final_hp: i32,
    /// 所选口径的 f（centi）。
    pub f_centi: i32,
    pub nodes_expanded: usize,
    pub elapsed_ms: u64,
    pub replay_ok: bool,
    /// 搜索的终止原因（k = n 时为空）
    pub termination: String,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub error: Option<String>,
    /// 求解出的后缀（k = n 时为空）
    #[serde(skip)]
    pub suffix: Vec<PlannedAction>,
}

fn eval_at(root: &BattleState, states: &[BattleState], a: &[PlannedAction], k: usize, policy: &SearchPolicy, refined: bool, metric: MetricKind) -> Point {
    let n = a.len();
    let s = &states[k];
    let turn = if k < n { s.player.turn_number } else { states[n - 1].player.turn_number };
    let mut p = Point {
        k,
        turn,
        refined,
        won: false,
        final_hp: 0,
        potions_used: 0,
        adjusted_final_hp: 0,
        f_centi: 0,
        nodes_expanded: 0,
        elapsed_ms: 0,
        replay_ok: false,
        termination: String::new(),
        error: None,
        suffix: Vec::new(),
    };
    let (claimed_won, claimed_lost) = if k == n {
        (s.won, s.player.cumulative_hp_lost - root.player.cumulative_hp_lost)
    } else {
        let mut pol = policy.clone();
        let elapsed = s.player.turn_number - root.player.turn_number;
        pol.max_turns = (policy.max_turns - elapsed).max(1);
        match SearchEngine.solve_state(s, &pol, &Sts2Content) {
            Ok(resp) => {
                p.nodes_expanded = resp.nodes_expanded;
                p.elapsed_ms = resp.stats.elapsed_ms;
                p.termination = resp.stats.termination.clone();
                p.suffix = resp.actions;
                // stats.hp_lost 是从求解的根 s 起掉的血；换算成从 root 起要加上前缀掉的
                (resp.stats.won, resp.stats.hp_lost + (s.player.cumulative_hp_lost - root.player.cumulative_hp_lost))
            }
            Err(e) => {
                p.error = Some(format!("求解失败: {e}"));
                return p;
            }
        }
    };
    let full: Vec<PlannedAction> = a[..k].iter().chain(p.suffix.iter()).cloned().collect();
    let fo = outcome::evaluate(root, &full, claimed_won, claimed_lost, policy);
    p.won = fo.metric_won;
    p.final_hp = fo.final_hp;
    p.potions_used = fo.potions_used;
    p.adjusted_final_hp = fo.adjusted_final_hp;
    p.f_centi = metric.centi(&fo).unwrap_or(i64::from(fo.adjusted_final_hp) * 100) as i32;
    p.replay_ok = fo.replay.ok;
    if !fo.replay.ok {
        p.error = Some(fo.replay.issues.join("; "));
    }
    p
}

// ---------------------------------------------------------------- 输出结构

#[derive(Clone, Debug, Serialize)]
#[serde(rename_all = "camelCase")]
pub struct Divergence {
    /// 关键分歧步：参照的第 k 个动作（1 起）
    pub k: usize,
    pub turn: i32,
    /// 回合内第几个动作（1 起）
    pub action_in_turn: usize,
    pub f_before: f64,
    pub f_at: f64,
    pub state: StateSummary,
    pub reference_action: ActionFacts,
    /// 搜索从 S_{k−1} 出发自己选的第一个动作
    pub search_action: Option<ActionFacts>,
    pub reference_turn: TurnSummary,
    pub search_turn: TurnSummary,
    pub category: String,
    /// 搜索第一个动作与参照等价（文字描述相同）时：搜索从 S_{k−1} 出发的整条路线与参照第一次分开的位置
    #[serde(skip_serializing_if = "Option::is_none")]
    pub departure: Option<Departure>,
    /// 参照在该回合（第一步等价时取整条路线分开的回合）「短期更亏」：敌人回合后（折算）生命更低，
    /// 或折算生命相同而敌人剩余生命更高
    pub short_term_cost: bool,
    pub short_term_hp_delta: i32,
    pub short_term_enemy_hp_delta: i32,
}

#[derive(Clone, Debug, Serialize)]
#[serde(rename_all = "camelCase")]
pub struct Departure {
    /// 第几个动作（1 起）
    pub k: usize,
    pub turn: i32,
    pub action_in_turn: usize,
    pub reference_action: Option<ActionFacts>,
    pub search_action: Option<ActionFacts>,
    pub reference_turn: TurnSummary,
    pub search_turn: TurnSummary,
    pub category: String,
}

fn turn_start_index(states: &[BattleState], j: usize) -> usize {
    let turn = states[j].player.turn_number;
    (0..=j).find(|&i| states[i].player.turn_number == turn).unwrap_or(j)
}

/// 两条路线（都从根开始）第一次在文字描述上不同的位置，从下标 `from` 开始找。
fn departure(root: &BattleState, ref_states: &[BattleState], a: &[PlannedAction], route: &[PlannedAction], from: usize) -> Option<Departure> {
    let rs = walk(root, route).ok()?;
    let mut j = from;
    loop {
        let ra = a.get(j);
        let sa = route.get(j);
        let rf = ra.map(|x| facts(&ref_states[j], ref_states.get(j + 1), x));
        let sf = sa.map(|x| facts(&rs[j], rs.get(j + 1), x));
        let same = match (&rf, &sf) {
            (Some(x), Some(y)) => x.text == y.text && x.choice_effect == y.choice_effect,
            (None, None) => return None,
            _ => false,
        };
        if !same {
            let st_idx = if ra.is_some() { j } else { j.min(ref_states.len() - 1) };
            let turn = ref_states[st_idx].player.turn_number;
            let rt = turn_summary(root, a, turn);
            let stt = turn_summary(root, route, turn);
            let category = match (&rf, &sf) {
                (Some(x), Some(y)) => classify(x, y, &rt, &stt).to_owned(),
                _ => "路线长度不同".to_owned(),
            };
            return Some(Departure {
                k: j + 1,
                turn,
                action_in_turn: j + 1 - turn_start_index(ref_states, st_idx),
                reference_action: rf,
                search_action: sf,
                reference_turn: rt,
                search_turn: stt,
                category,
            });
        }
        j += 1;
    }
}

#[derive(Clone, Debug, Serialize)]
#[serde(rename_all = "camelCase")]
pub struct AuditResult {
    pub name: String,
    pub policy: serde_json::Value,
    pub tolerance: i32,
    /// f 用的口径（v1 / v2 / v2-literal）。
    pub metric: &'static str,
    pub reference_actions: usize,
    pub reference_turns: i32,
    pub reference_adjusted_final_hp: f64,
    pub own_adjusted_final_hp: f64,
    pub regret: f64,
    pub points: Vec<Point>,
    pub analysis: CurveAnalysis,
    pub shape: &'static str,
    /// 第一次达到处的分歧步
    pub divergence: Option<Divergence>,
    /// 此后始终保持处的分歧步（与第一次达到不同时）
    pub stay_divergence: Option<Divergence>,
    pub solves: usize,
    pub nodes_total: u64,
    /// 曲线上的最高点（可能高于参照：参照前缀 + 搜索后缀拼出了更好的路线）
    pub best_k: usize,
    pub best_f: f64,
    /// 最高点那条完整路线（高于参照时可用来改进参照）
    #[serde(skip_serializing_if = "Option::is_none")]
    pub best_route: Option<Vec<PlannedAction>>,
}

fn divergence_at(root: &BattleState, states: &[BattleState], a: &[PlannedAction], pts: &BTreeMap<usize, Point>, k: usize) -> Option<Divergence> {
    if k == 0 {
        return None;
    }
    let prev = pts.get(&(k - 1))?;
    let at = pts.get(&k)?;
    let before = &states[k - 1];
    let turn = before.player.turn_number;
    // states[i] 是第 i+1 个动作之前的状态；该回合的第一个动作下标
    let turn_start = (0..k).find(|&i| states[i].player.turn_number == turn).unwrap_or(k - 1);
    let ref_action = facts(before, Some(&states[k]), &a[k - 1]);
    let search_action = prev.suffix.first().map(|sa| {
        let mut s = before.clone();
        let ok = outcome::apply(&mut s, sa).is_ok();
        facts(before, ok.then_some(&s), sa)
    });
    let search_route: Vec<PlannedAction> = a[..k - 1].iter().chain(prev.suffix.iter()).cloned().collect();
    let rt = turn_summary(root, a, turn);
    let st = turn_summary(root, &search_route, turn);
    let mut category = match &search_action {
        Some(s) => classify(&ref_action, s, &rt, &st).to_owned(),
        None => "搜索无动作".to_owned(),
    };
    let dep = if category.starts_with("等价动作") {
        let d = departure(root, states, a, &search_route, k);
        if let Some(d) = &d {
            category = format!("等价首步→{}", d.category);
        }
        d
    } else {
        None
    };
    // 短期比较：第一步等价时看整条路线真正分开的那个回合
    let (hp_delta, enemy_delta) = match &dep {
        Some(d) => (d.reference_turn.adjusted_after - d.search_turn.adjusted_after, d.reference_turn.enemy_hp_after - d.search_turn.enemy_hp_after),
        None => (rt.adjusted_after - st.adjusted_after, rt.enemy_hp_after - st.enemy_hp_after),
    };
    Some(Divergence {
        k,
        turn,
        action_in_turn: k - turn_start,
        f_before: hp(prev.f_centi),
        f_at: hp(at.f_centi),
        state: summarize(before),
        reference_action: ref_action,
        search_action,
        short_term_cost: hp_delta < 0 || (hp_delta == 0 && enemy_delta > 0),
        short_term_hp_delta: hp_delta,
        short_term_enemy_hp_delta: enemy_delta,
        reference_turn: rt,
        search_turn: st,
        category,
        departure: dep,
    })
}

fn hp(centi: i32) -> f64 {
    f64::from(centi) / 100.0
}

#[allow(clippy::too_many_arguments)]
pub fn audit(
    name: &str,
    root: &BattleState,
    a: &[PlannedAction],
    policy: &SearchPolicy,
    policy_value: serde_json::Value,
    tolerance: i32,
    refine: bool,
    metric: MetricKind,
) -> Result<AuditResult, String> {
    let n = a.len();
    if n == 0 {
        return Err("参照动作序列为空".to_owned());
    }
    let states = walk(root, a)?;
    if !states[n].won {
        eprintln!("注意: 参照路线没有打赢");
    }
    let ends: Vec<bool> = a.iter().map(|x| matches!(x, PlannedAction::EndTurn { .. })).collect();
    let bounds = turn_bounds(&ends);
    let mut pts: BTreeMap<usize, Point> = BTreeMap::new();
    let progress = |p: &Point| {
        eprintln!(
            "  k={:>3} 回合 {:>2}{} f={:>7} 节点 {:>7}{}",
            p.k,
            p.turn,
            if p.refined { "*" } else { " " },
            outcome::fmt_centi(i64::from(p.f_centi)),
            p.nodes_expanded,
            p.error.as_deref().map(|e| format!("  !! {e}")).unwrap_or_default()
        )
    };
    for &k in &bounds {
        let p = eval_at(root, &states, a, k, policy, false, metric);
        progress(&p);
        pts.insert(k, p);
    }
    let ref_f = pts[&n].f_centi;
    let target = ref_f - tolerance * 100;
    let curve = |pts: &BTreeMap<usize, Point>| pts.values().map(|p| (p.k, p.f_centi)).collect::<Vec<_>>();
    let drop = NONMONOTONE_DROP * 100;
    let coarse = analyze_scaled(&curve(&pts), target, drop);
    if refine {
        for k in refine_ks(&bounds, &coarse) {
            let p = eval_at(root, &states, a, k, policy, true, metric);
            progress(&p);
            pts.insert(k, p);
        }
    }
    let analysis = analyze_scaled(&curve(&pts), target, drop);
    let divergence = divergence_at(root, &states, a, &pts, analysis.first_reach);
    let stay_divergence = if analysis.stay_from != analysis.first_reach {
        divergence_at(root, &states, a, &pts, analysis.stay_from)
    } else {
        None
    };
    let own = pts[&0].f_centi;
    let best = pts.values().filter(|p| p.replay_ok).max_by_key(|p| (p.f_centi, std::cmp::Reverse(p.k))).unwrap_or(&pts[&n]);
    let (best_k, best_f) = (best.k, best.f_centi);
    let best_route = (best_f > ref_f).then(|| a[..best_k].iter().chain(best.suffix.iter()).cloned().collect());
    Ok(AuditResult {
        name: name.to_owned(),
        policy: policy_value,
        tolerance,
        metric: metric.name(),
        reference_actions: n,
        reference_turns: states[n - 1].player.turn_number - root.player.turn_number + 1,
        reference_adjusted_final_hp: hp(ref_f),
        own_adjusted_final_hp: hp(own),
        regret: hp(ref_f - own),
        solves: pts.values().filter(|p| p.k < n).count(),
        nodes_total: pts.values().map(|p| p.nodes_expanded as u64).sum(),
        shape: analysis.shape,
        best_k,
        best_f: hp(best_f),
        best_route,
        analysis,
        points: pts.into_values().collect(),
        divergence,
        stay_divergence,
    })
}

// ---------------------------------------------------------------- 命令行

fn load_reference(path: &str, name: &str) -> Result<Vec<PlannedAction>, String> {
    crate::load_actions(path, name)
}

pub fn run(args: &[String]) -> Result<(), String> {
    let mut input = None;
    let mut cli = crate::policy::CliOverrides::default();
    let mut policy_file = None;
    let mut reference = None;
    let mut name = None;
    let mut tolerance = 0i32;
    let mut metric = MetricKind::V2;
    let mut refine = true;
    let mut json_out = None;
    let mut it = args.iter();
    while let Some(a) = it.next() {
        if cli.take(a, &mut it)? {
            continue;
        }
        match a.as_str() {
            "-h" | "--help" => {
                print!("{USAGE}");
                return Ok(());
            }
            "--policy" => policy_file = Some(it.next().ok_or("--policy 后面缺少文件路径")?.clone()),
            "--reference" => reference = Some(it.next().ok_or("--reference 后面缺少文件路径")?.clone()),
            "--name" => name = Some(it.next().ok_or("--name 后面缺少根名")?.clone()),
            "--tolerance" => tolerance = crate::parse_num(a, it.next())?,
            "--metric" => metric = MetricKind::parse(it.next().ok_or("--metric 后面缺少口径名")?)?,
            "--no-refine" => refine = false,
            "--json-out" => json_out = Some(it.next().ok_or("--json-out 后面缺少文件路径")?.clone()),
            s if s.starts_with('-') => return Err(format!("audit-divergence 不认识的参数: {s}\n\n{USAGE}")),
            s if input.is_none() => input = Some(s.to_owned()),
            s => return Err(format!("多余的参数: {s}")),
        }
    }
    let input = input.ok_or_else(|| format!("需要场景或根状态文件\n\n{USAGE}"))?;
    let reference = reference.ok_or_else(|| format!("需要 --reference\n\n{USAGE}"))?;
    let name = name.unwrap_or_else(|| {
        std::path::Path::new(&input).file_stem().map(|s| s.to_string_lossy().into_owned()).unwrap_or_default()
    });
    let (policy, policy_value) = crate::policy::resolve(crate::bench::bench_base_policy(), policy_file.as_deref(), &cli)?;
    let root = crate::load_root(&input)?;
    let actions = load_reference(&reference, &name)?;
    eprintln!("{name}: 参照 {} 个动作，被审策略束宽 {} 节点 {}", actions.len(), policy.beam_width, policy.max_nodes);
    let res = audit(&name, &root, &actions, &policy, policy_value, tolerance, refine, metric)?;
    print_report(&res);
    if let Some(path) = json_out {
        let text = serde_json::to_string_pretty(&res).map_err(|e| format!("序列化失败: {e}"))?;
        std::fs::write(&path, text + "\n").map_err(|e| format!("写入 {path}: {e}"))?;
    }
    Ok(())
}

fn print_turn(label: &str, t: &TurnSummary) {
    println!(
        "    {label}: 出牌 [{}]{}  结束前 生命 {} 格挡 {} 敌总血 {}{}  → 敌人回合后 生命 {} 敌总血 {}（累计用药 {}，折算 {}）",
        t.cards.join(", "),
        if t.potions.is_empty() { String::new() } else { format!(" 药水 [{}]", t.potions.join(", ")) },
        t.hp_before_end,
        t.block_before_end,
        t.enemy_hp_before_end,
        if t.combat_ended { "（本回合战斗结束）" } else { "" },
        t.hp_after,
        t.enemy_hp_after,
        t.potions_so_far,
        t.adjusted_after
    );
}

fn print_divergence(label: &str, d: &Divergence) {
    println!("{label}: 参照第 {} 个动作（第 {} 回合第 {} 个动作），f {} → {}  类别: {}", d.k, d.turn, d.action_in_turn, d.f_before, d.f_at, d.category);
    let s = &d.state;
    println!(
        "  局面: 生命 {}/{} 格挡 {} 能量 {}{}  抽牌堆 {} 弃牌堆 {}{}",
        s.hp,
        s.max_hp,
        s.block,
        s.energy,
        if s.stars > 0 { format!(" 星 {}", s.stars) } else { String::new() },
        s.draw_count,
        s.discard_count,
        if s.pending_choice { "（停在待选项上）" } else { "" }
    );
    println!("  手牌: {}", s.hand.join(", "));
    println!("  药水: {}", if s.potions.is_empty() { "无".to_owned() } else { s.potions.join(", ") });
    if !s.powers.is_empty() {
        println!("  能力: {}", s.powers.join(" "));
    }
    for e in &s.enemies {
        println!("  敌人: {e}");
    }
    let fx = |f: &ActionFacts| {
        if f.choice_effect.is_empty() { f.text.clone() } else { format!("{}  （{}）", f.text, f.choice_effect.join("；")) }
    };
    println!("  参照: {}", fx(&d.reference_action));
    println!("  搜索: {}", d.search_action.as_ref().map(fx).unwrap_or_else(|| "（无）".to_owned()));
    print_turn("参照本回合", &d.reference_turn);
    print_turn("搜索本回合", &d.search_turn);
    if let Some(p) = &d.departure {
        println!("  搜索第一步与参照等价；它的整条路线在第 {} 个动作（第 {} 回合第 {} 个动作）才分开，类别: {}", p.k, p.turn, p.action_in_turn, p.category);
        println!("    参照: {}", p.reference_action.as_ref().map(fx).unwrap_or_else(|| "（路线已结束）".to_owned()));
        println!("    搜索: {}", p.search_action.as_ref().map(fx).unwrap_or_else(|| "（路线已结束）".to_owned()));
        print_turn("参照该回合", &p.reference_turn);
        print_turn("搜索该回合", &p.search_turn);
    }
    println!(
        "  短期: 参照{}（敌人回合后折算生命差 {:+}，敌总血差 {:+}）",
        if d.short_term_cost { "更亏" } else { "不亏" },
        d.short_term_hp_delta,
        d.short_term_enemy_hp_delta
    );
}

fn print_report(r: &AuditResult) {
    println!(
        "{}: 参照 {} 动作 {} 回合，折算（{}）{}；被审策略自己 {}，遗憾 {}（容差 {}）",
        r.name, r.reference_actions, r.reference_turns, r.metric, r.reference_adjusted_final_hp, r.own_adjusted_final_hp, r.regret, r.tolerance
    );
    println!("曲线 f(k)（* 为回合内细化点）:");
    for p in &r.points {
        println!(
            "  k={:>3} 回合 {:>2}{}  {} f={:>7}  终局 {:>3} 药 {}  节点 {:>7}{}",
            p.k,
            p.turn,
            if p.refined { "*" } else { " " },
            if p.won { "胜" } else { "负" },
            outcome::fmt_centi(i64::from(p.f_centi)),
            p.final_hp,
            p.potions_used,
            p.nodes_expanded,
            p.error.as_deref().map(|e| format!("  !! {e}")).unwrap_or_default()
        );
    }
    let a = &r.analysis;
    println!(
        "形状: {}  第一次达到 k={}  此后始终保持 k={}  部分追回 {} 次  最大回落 {}{}",
        a.shape,
        a.first_reach,
        a.stay_from,
        a.partial_gains,
        outcome::fmt_centi(i64::from(a.max_drop)),
        if a.non_monotone { "（明显不单调）" } else { "" }
    );
    if let Some(d) = &r.divergence {
        print_divergence("关键分歧步（第一次达到）", d);
    }
    if let Some(d) = &r.stay_divergence {
        print_divergence("关键分歧步（此后始终保持）", d);
    }
    if r.best_f > r.reference_adjusted_final_hp {
        println!("曲线最高点 k={} f={}，高于参照 {}（参照前缀 + 搜索后缀拼出了更好的路线）", r.best_k, r.best_f, r.reference_adjusted_final_hp);
    }
    println!("求解 {} 次，节点合计 {}", r.solves, r.nodes_total);
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn one_step_curve() {
        let pts = [(0, 10), (3, 10), (7, 30), (10, 30)];
        let a = analyze(&pts, 30);
        assert_eq!((a.first_reach, a.stay_from, a.shape, a.partial_gains), (7, 7, "oneStep", 0));
        assert!(!a.non_monotone);
    }

    #[test]
    fn multi_step_curve_counts_partial_gains() {
        let pts = [(0, 10), (3, 15), (5, 15), (7, 22), (9, 30), (10, 30)];
        let a = analyze(&pts, 30);
        assert_eq!((a.first_reach, a.stay_from, a.shape, a.partial_gains), (9, 9, "multiStep", 2));
    }

    #[test]
    fn reach_then_drop_reports_both_positions() {
        // 第 3 步就追上，第 5 步又掉回去（搜索不单调），第 8 步起一直保持
        let pts = [(0, 10), (3, 30), (5, 12), (8, 30), (10, 30)];
        let a = analyze(&pts, 30);
        assert_eq!((a.first_reach, a.stay_from, a.shape), (3, 8, "reachThenDrop"));
        assert_eq!(a.max_drop, 18);
        assert!(a.non_monotone);
    }

    #[test]
    fn tolerance_lowers_target() {
        let pts = [(0, 10), (4, 27), (6, 30)];
        assert_eq!(analyze(&pts, 30).first_reach, 6);
        assert_eq!(analyze(&pts, 30 - 3).first_reach, 4);
        // 已经达到（遗憾不超过容差）：第一次达到就是 0
        assert_eq!(analyze(&pts, 30 - 25).first_reach, 0);
    }

    #[test]
    fn small_drop_is_not_non_monotone_and_above_target_counts() {
        let pts = [(0, 20), (2, 18), (4, 35), (6, 31)];
        let a = analyze(&pts, 31);
        assert_eq!((a.first_reach, a.stay_from, a.shape), (4, 4, "oneStep"));
        assert_eq!(a.max_drop, 4);
        assert!(!a.non_monotone);
    }

    #[test]
    fn bounds_and_refine_ranges() {
        // 动作: P P E P P P E P  → 边界 0, 3, 7, 8
        let ends = [false, false, true, false, false, false, true, false];
        let b = turn_bounds(&ends);
        assert_eq!(b, [0, 3, 7, 8]);
        // 最后一个动作是 EndTurn 时不重复 n
        assert_eq!(turn_bounds(&[false, true]), [0, 2]);
        let a = analyze(&[(0, 0), (3, 0), (7, 9), (8, 9)], 9);
        assert_eq!(refine_ks(&b, &a), [4, 5, 6]);
        let a = analyze(&[(0, 0), (3, 9), (7, 0), (8, 9)], 9);
        // 第一次达到在 3（细化 1,2），此后保持在 8（细化区间为空）
        assert_eq!(refine_ks(&b, &a), [1, 2]);
        // 第一次达到在 0：不细化
        let a = analyze(&[(0, 9), (3, 9), (7, 9), (8, 9)], 9);
        assert!(refine_ks(&b, &a).is_empty());
    }

    #[test]
    fn classify_rules() {
        let pc = |item: &str, ty: &str, target: Option<i32>| ActionFacts {
            kind: "PlayCard".into(),
            text: format!("出牌 {item} {target:?}"),
            item: Some(item.into()),
            card_type: Some(ty.into()),
            target,
            ..Default::default()
        };
        let pot = ActionFacts { kind: "UsePotion".into(), text: "药水 FirePotion".into(), item: Some("FirePotion".into()), ..Default::default() };
        let end = ActionFacts { kind: "EndTurn".into(), text: "结束回合".into(), ..Default::default() };
        let end_pick = ActionFacts { kind: "EndTurn".into(), text: "结束回合 选择 [[1]]".into(), choices: Some(vec![vec![1]]), ..Default::default() };
        let t = |cards: &[&str]| TurnSummary { cards: cards.iter().map(|s| s.to_string()).collect(), ..Default::default() };
        let x = t(&["A"]);
        assert_eq!(classify(&pot, &pc("A", "Attack", None), &x, &x), "用药时机：参照此时用药");
        assert_eq!(classify(&pc("A", "Attack", None), &pot, &x, &x), "用药时机：搜索此时用药");
        assert_eq!(classify(&pc("A", "Attack", Some(2)), &pc("A", "Attack", Some(3)), &x, &x), "目标选择");
        assert_eq!(classify(&pc("A", "Attack", None), &pc("B", "Skill", None), &t(&["A", "B"]), &t(&["B", "A"])), "出牌顺序");
        assert_eq!(classify(&pc("P", "Power", None), &pc("B", "Attack", None), &t(&["P"]), &t(&["B"])), "先铺能力：参照先出能力");
        assert_eq!(classify(&end, &pc("B", "Attack", None), &t(&["A"]), &t(&["A", "B"])), "结束回合时机：参照先收手");
        assert_eq!(classify(&pc("D", "Skill", None), &pc("S", "Attack", None), &t(&["D"]), &t(&["S"])), "攻防取舍：参照先出技能");
        // 描述完全相同 = 等价动作；结束回合只差选择 = 选牌类决策
        assert_eq!(classify(&pc("A", "Attack", Some(2)), &pc("A", "Attack", Some(2)), &x, &x), "等价动作：后续求解不稳定");
        assert_eq!(classify(&end, &end.clone(), &x, &x), "等价动作：后续求解不稳定");
        assert_eq!(classify(&end, &end_pick, &x, &x), "选牌类决策");
    }

    #[test]
    fn audit_runs_in_process_on_a_small_root() {
        let path = format!("{}/../scenarios/silent-two-enemies.json", env!("CARGO_MANIFEST_DIR"));
        let sc: crate::scenario::Scenario = serde_json::from_slice(&std::fs::read(&path).unwrap()).unwrap();
        let root = crate::scenario::build(&sc).unwrap();
        let strong = SearchPolicy { beam_width: 30, max_nodes: 20000, time_budget_ms: 0, ..Default::default() };
        let reference = SearchEngine.solve_state(&root, &strong, &Sts2Content).unwrap().actions;
        let weak = SearchPolicy { beam_width: 2, max_nodes: 2000, time_budget_ms: 0, ..Default::default() };
        let r = audit("t", &root, &reference, &weak, serde_json::Value::Null, 0, true, MetricKind::V2).unwrap();
        let n = reference.len();
        assert_eq!(r.points.first().unwrap().k, 0);
        assert_eq!(r.points.last().unwrap().k, n);
        assert!(r.points.iter().all(|p| p.replay_ok), "{:?}", r.points.iter().map(|p| &p.error).collect::<Vec<_>>());
        // f(n) 就是参照本身的回放结果
        let fo = outcome::evaluate(&root, &reference, true, 0, &SearchPolicy::default());
        let v2 = fo.metric_v2.as_ref().unwrap().adjusted_centi;
        assert_eq!(r.reference_adjusted_final_hp, v2 as f64 / 100.0);
        assert!(r.points[r.points.len() - 1].f_centi >= r.analysis.target);
        if r.analysis.first_reach > 0 {
            let d = r.divergence.as_ref().unwrap();
            let t = f64::from(r.analysis.target) / 100.0;
            assert!(d.f_before < t && d.f_at >= t);
        }
    }
}
