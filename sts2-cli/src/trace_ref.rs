//! `sts2 trace-ref`：给定一条参照路线，报告搜索在每一趟、每一回合里把它（或与它同一局面的节点）
//! 留下还是丢掉、丢在哪一道关口、排第几。
//!
//! 做法：从根逐步执行参照动作，记下每个前缀状态的规范化哈希（与搜索节点的 `state_hash` 同一函数，
//! 与牌柄号无关；**但按牌堆次序哈希**，同一回合换了出牌次序到达的局面一般哈希不同）与顺序无关哈希
//! （`packer::hash_order_free_key`），一并装进 `sts2_search::ref_trace`，照常求解（可带精修），再按趟
//! 汇总事件。报告两列：「精确」只认精确哈希；「等价」另认顺序无关哈希相同的节点（换序到达同一局面
//! 算保住）。只在并行度 1 下有意义，强制 1。

use serde::Serialize;
use std::collections::BTreeMap;
use sts2_kernel::BattleState;
use sts2_search::PlannedAction;
use sts2_search::packer::{hash_canonical_key, hash_order_free_key};
use sts2_search::ref_trace::{self, RefEvent, RefPoint, RefTraceReport};

use crate::outcome::MetricKind;
use sts2_search::eval::{EvalMode, RootEvalBaseline, beam_rank_score_breakdown, evaluate_fast, evaluate_full_details};

pub const USAGE: &str = "\
用法:
  sts2 trace-ref <scenario.json|root.json> --reference <参照.json> [--name 根名] [--policy <策略.json>]
                 [--beam N] [--nodes N] [--refine-turns N] [--json-out <结果.json>] [--all-passes]

  沿参照路线（PlannedAction 数组，或 bench 结果 / 参照表里名为 --name 的根，取 best.actions 或 actions）
  从根逐步执行，记下每个前缀状态的规范化哈希；求解（策略规则同 bench，并行度强制 1、不限时）时，
  搜索每碰到这些状态就记一条事件：生成、现任解剪枝、选择树内重复、置换表支配 / 不收、束截断
  （回合内 / 回合边界短名单 / 回合边界最终；保留与否、按截断主分数的名次、入围线）、作为父节点展开。

  文字报告：每一趟（自适应各级、A / B 两段、精修各步）里参照的回合边界保留到第几回合，第一处丢失
  在哪一道关口、排第几、分数离入围线多远；回合内丢失时给出回合内最后保住的参照动作与下一步的去向。
  --all-passes 列出所有趟（默认只列碰到过参照状态的趟）。--json-out 写出全部事件。
";

#[derive(Serialize)]
#[serde(rename_all = "camelCase")]
struct RefStep {
    k: usize,
    turn: u16,
    boundary: bool,
    hash: String,
    action: Option<String>,
}

#[derive(Serialize)]
#[serde(rename_all = "camelCase")]
struct PassSummary {
    pass: u32,
    label: String,
    events: usize,
    /// 参照回合边界在本趟里保住的最后一个回合（0 = 起点）。
    kept_through_turn: Option<u16>,
    /// 第一处丢失的描述。
    loss: Option<String>,
    /// 第一处丢失若是束截断：参照局面与入围线 / 第一名的分项比较。
    #[serde(skip_serializing_if = "Option::is_none")]
    explain: Option<String>,
    /// 第一处丢失若是束截断：那条截断事件（关口、名次、束宽……），供脚本统计。
    #[serde(skip_serializing_if = "Option::is_none")]
    cut_event: Option<RefEvent>,
    /// 同上，按「等价」认点（换序到达同一局面也算保住）。
    equiv_kept_through_turn: Option<u16>,
    equiv_loss: Option<String>,
    #[serde(skip_serializing_if = "Option::is_none")]
    equiv_cut_event: Option<RefEvent>,
}

#[derive(Serialize)]
#[serde(rename_all = "camelCase")]
struct TraceOutput {
    name: String,
    reference_len: usize,
    reference_turns: u16,
    steps: Vec<RefStep>,
    passes: Vec<PassSummary>,
    won: bool,
    final_hp: i32,
    report: RefTraceReport,
}

fn describe(a: &PlannedAction) -> String {
    match a {
        PlannedAction::TurnSetup { .. } => "回合开始选择".into(),
        PlannedAction::PlayCard { card_handle, target_handle, choices } => {
            format!("出牌#{card_handle}{}{}", target_handle.map(|t| format!("→{t}")).unwrap_or_default(), choice_text(choices))
        }
        PlannedAction::UsePotion { potion_slot, potion_id, choices, .. } => {
            format!("药水{potion_id:?}(栏{potion_slot}){}", choice_text(choices))
        }
        PlannedAction::EndTurn { choices } => format!("结束回合{}", choice_text(choices)),
    }
}

fn choice_text(c: &Option<Vec<Vec<usize>>>) -> String {
    match c {
        Some(v) if !v.is_empty() => format!(" 选{v:?}"),
        _ => String::new(),
    }
}

/// 参照路线上每个前缀的点。
/// 从搜索实际用的根（`prepare_root_for_search` 准备过的，回合历史压缩等）出发，
/// 否则回合边界之后的哈希会因历史记录的形状不同而对不上。
pub fn reference_points(root: &BattleState, actions: &[PlannedAction]) -> Result<Vec<(sts2_search::hash::StateHash, RefPoint)>, String> {
    let prepared = sts2_search::coordinator::prepare_root_for_search(root, &sts2_content::Sts2Content);
    let states = crate::audit::walk(prepared.as_ref().unwrap_or(root), actions)?;
    let mut turn = 0u16;
    let mut out = Vec::with_capacity(states.len());
    for (k, s) in states.iter().enumerate() {
        let boundary = k == 0 || matches!(actions[k - 1], PlannedAction::EndTurn { .. });
        if k > 0 && boundary {
            turn += 1;
        }
        out.push((hash_canonical_key(s), RefPoint { k: k as u32, turn, boundary }));
    }
    Ok(out)
}

/// 参照路线上每个前缀的顺序无关哈希（低 64 位，0 映射为 1，与搜索里的签名同一取法）。
pub fn reference_points_order_free(root: &BattleState, actions: &[PlannedAction]) -> Result<Vec<(u64, RefPoint)>, String> {
    let prepared = sts2_search::coordinator::prepare_root_for_search(root, &sts2_content::Sts2Content);
    let states = crate::audit::walk(prepared.as_ref().unwrap_or(root), actions)?;
    let mut turn = 0u16;
    let mut out = Vec::with_capacity(states.len());
    for (k, s) in states.iter().enumerate() {
        let boundary = k == 0 || matches!(actions[k - 1], PlannedAction::EndTurn { .. });
        if k > 0 && boundary {
            turn += 1;
        }
        let h = hash_order_free_key(s).0 as u64;
        out.push((if h == 0 { 1 } else { h }, RefPoint { k: k as u32, turn, boundary }));
    }
    Ok(out)
}

fn fmt_score(x: f64) -> String {
    if x.abs() >= 1e5 {
        format!("{:.0}k", x / 1000.0)
    } else {
        format!("{x:.0}")
    }
}

fn gate_text(e: &RefEvent) -> String {
    match e.stage {
        "pruneMid" | "pruneShortlist" | "pruneTurn" | "pruneSetup" => {
            let gate = match e.stage {
                "pruneMid" => "回合内束截断",
                "pruneShortlist" => "回合边界短名单截断（推演前，按束排名分）",
                "pruneTurn" => "回合边界最终截断",
                _ => "开局待选项截断",
            };
            let gap = match (e.score, e.cutoff) {
                (Some(s), Some(c)) => format!("，离入围线差 {}", fmt_score(c - s)),
                _ => String::new(),
            };
            let roll = match (e.beam_rank_score, e.rollout_score) {
                (Some(b), Some(r)) => format!("（束排名分 {}、推演分 {}）", fmt_score(b), fmt_score(r)),
                (Some(b), None) => format!("（束排名分 {}）", fmt_score(b)),
                _ => String::new(),
            };
            format!(
                "{gate}{}：名次 {}/{}（束宽 {}，保留 {}），主分数 {}{roll}，入围线 {}、第一名 {}{gap}",
                if e.kept == Some(true) { "保留" } else { "丢弃" },
                e.rank.unwrap_or(0),
                e.total.unwrap_or(0),
                e.width.unwrap_or(0),
                e.kept_count.unwrap_or(0),
                e.score.map(fmt_score).unwrap_or_default(),
                e.cutoff.map(fmt_score).unwrap_or_default(),
                e.best.map(fmt_score).unwrap_or_default(),
            )
        }
        "ttDominated" => "生成时被置换表支配剪掉".into(),
        "ttReject" => "提交时置换表不收（同局面已有不劣的标签）".into(),
        "incumbentPruned" => "被现任解剪枝剪掉".into(),
        "localChoiceDup" => "同一父节点选择树内重复".into(),
        "notExpandedBudget" => "在前沿里但本回合节点额度用完、没展开".into(),
        other => other.into(),
    }
}

/// 一点在最后一次截断里的事件组（同一次截断可能有几份等价的节点：同回合层、同深度、同关口）。
fn last_prune_group<'a>(evs: &[&'a RefEvent], k: u32) -> Vec<&'a RefEvent> {
    let Some(last) = evs.iter().copied().filter(|e| e.k == k && e.kept.is_some()).last() else {
        return Vec::new();
    };
    evs.iter()
        .copied()
        .filter(|e| e.k == k && e.kept.is_some() && e.turn_layer == last.turn_layer && e.depth == last.depth && e.stage == last.stage)
        .collect()
}

/// 一点在本趟里的结局：保住（进了下一波前沿）、丢在哪一道关口、或根本没生成。
fn first_cut<'a>(evs: &[&'a RefEvent], k: u32) -> Option<&'a RefEvent> {
    let g = last_prune_group(evs, k);
    if g.iter().any(|e| e.kept == Some(true)) {
        return None;
    }
    // 几份都丢时取精确的那份（没有精确的取第一份）
    g.iter().copied().find(|e| e.equiv.is_none()).or_else(|| g.first().copied())
}

fn point_fate(evs: &[&RefEvent], k: u32) -> (bool, bool, Option<String>) {
    let mine: Vec<&&RefEvent> = evs.iter().filter(|e| e.k == k).collect();
    let generated = mine.iter().any(|e| matches!(e.stage, "gen" | "genTerminal" | "expand"));
    // 保住 = 作为父节点展开过；没展开时看最后一次截断（同一次截断里有任一份保留即算）
    let group = last_prune_group(evs, k);
    let last_kept = group.iter().any(|e| e.kept == Some(true));
    let kept = mine.iter().any(|e| e.stage == "expand") || last_kept;
    // 同一局面可能有几份（置换表不收的是重复的那份）：有截断记录时以最后一次截断为准
    let loss = first_cut(evs, k)
        .map(|e| gate_text(e))
        .or_else(|| {
            mine.iter()
                .filter(|e| matches!(e.stage, "ttDominated" | "ttReject" | "incumbentPruned" | "localChoiceDup" | "notExpandedBudget"))
                .map(|e| gate_text(e))
                .next()
        });
    (generated, kept, loss)
}

fn summarize_pass(pass: u32, label: &str, evs: &[&RefEvent], steps: &[RefStep]) -> PassSummary {
    let boundaries: Vec<&RefStep> = steps.iter().filter(|s| s.boundary).collect();
    // 起点：本趟里最小的「被展开」的参照点所在回合
    let start = evs.iter().filter(|e| e.stage == "expand").map(|e| e.ref_turn).min();
    let mut kept_through = None;
    let mut loss = None;
    let mut cut_event = None;
    if let Some(t0) = start {
        kept_through = Some(t0);
        for b in boundaries.iter().filter(|b| b.turn > t0) {
            let (generated, kept, why) = point_fate(evs, b.k as u32);
            let terminal = evs.iter().any(|e| e.k == b.k as u32 && e.stage == "genTerminal");
            if terminal {
                kept_through = Some(b.turn);
                loss = Some(format!("参照终局（k={}）作为终局候选出现", b.k));
                break;
            }
            if kept {
                kept_through = Some(b.turn);
                continue;
            }
            let prev_turn = b.turn - 1;
            if generated {
                cut_event = first_cut(evs, b.k as u32).cloned();
                loss = Some(format!(
                    "第 {} 回合开头（k={}）生成了但没保住：{}",
                    b.turn + 1,
                    b.k,
                    why.unwrap_or_else(|| "（没有截断记录：本趟在这之前结束，或回合层被提前截断）".into())
                ));
            } else {
                // 回合内：逐个参照动作看
                let intra: Vec<&RefStep> = steps.iter().filter(|s| s.turn == prev_turn && !s.boundary).collect();
                let mut last_kept: Option<usize> = None;
                let mut first_lost: Option<String> = None;
                let mut reappear = Vec::new();
                for s in &intra {
                    let (g, kp, why) = point_fate(evs, s.k as u32);
                    if !kp && first_lost.is_none() && cut_event.is_none() {
                        cut_event = first_cut(evs, s.k as u32).cloned();
                    }
                    if kp {
                        if first_lost.is_some() {
                            reappear.push(s.k);
                        }
                        last_kept = Some(s.k);
                    } else if first_lost.is_none() {
                        first_lost = Some(if g {
                            format!("k={}（{}）生成了但没保住：{}", s.k, s.action.clone().unwrap_or_default(), why.unwrap_or_else(|| "？".into()))
                        } else {
                            format!("k={}（{}）没有生成（动作没被枚举、被部分序约简换序，或父节点没展开）", s.k, s.action.clone().unwrap_or_default())
                        });
                    }
                }
                let start_k = boundaries.iter().find(|x| x.turn == prev_turn).map_or(0, |x| x.k);
                let bwhy = why.map(|w| format!("；回合边界本身：{w}")).unwrap_or_default();
                loss = Some(format!(
                    "第 {} 回合内丢失（回合开头 k={start_k}，回合边界 k={} 没有生成）：回合内最后保住的参照点 {}；第一处丢失 {}{}{bwhy}",
                    prev_turn + 1,
                    b.k,
                    last_kept.map_or("（无）".to_owned(), |k| format!("k={k}")),
                    first_lost.unwrap_or_else(|| "（回合内每一点都保住了，但结束回合后的局面没出现）".into()),
                    if reappear.is_empty() { String::new() } else { format!("；之后又出现 k={reappear:?}（换序到达）") },
                ));
            }
            break;
        }
    }
    if loss.is_none() {
        if let Some(e) = evs.iter().find(|e| e.stage == "genTerminal" && steps.last().is_some_and(|l| l.k == e.k as usize)) {
            loss = Some(format!("参照终局（k={}）作为终局候选出现", e.k));
        }
    }
    PassSummary {
        pass,
        label: label.to_owned(),
        events: evs.len(),
        kept_through_turn: kept_through,
        loss,
        explain: None,
        cut_event,
        equiv_kept_through_turn: None,
        equiv_loss: None,
        equiv_cut_event: None,
    }
}

/// 精确与等价两种认点各汇总一次：精确只用 `equiv` 为空的事件，等价用全部事件。
fn summarize_pass_both(pass: u32, label: &str, evs: &[&RefEvent], steps: &[RefStep]) -> PassSummary {
    let exact: Vec<&RefEvent> = evs.iter().copied().filter(|e| e.equiv.is_none()).collect();
    let mut p = summarize_pass(pass, label, &exact, steps);
    let q = summarize_pass(pass, label, evs, steps);
    p.events = evs.len();
    p.equiv_kept_through_turn = q.kept_through_turn;
    p.equiv_loss = q.loss;
    p.equiv_cut_event = q.cut_event;
    p
}

/// 一个局面的束排名分分项（按本趟的评估模式；药水机会成本按 0 计，诊断只比局面）。
fn breakdown(state: &BattleState, base: &RootEvalBaseline, mode: EvalMode, action_count: usize) -> (f64, Vec<(&'static str, f64)>) {
    let c = &sts2_content::Sts2Content;
    let fast = evaluate_fast(state, c, base, None);
    let full = evaluate_full_details(state, c, &fast, base);
    beam_rank_score_breakdown(&fast, &full, base, mode, 0, action_count.min(u16::MAX as usize) as u16)
}

fn mode_of(label: &str) -> EvalMode {
    if label.contains("SetupAndSurvival") {
        EvalMode::SetupAndSurvival
    } else if label.contains("Offense") {
        EvalMode::Offense
    } else {
        EvalMode::Balanced
    }
}

/// 第一处被截断丢掉的参照点：参照局面与入围线上的保留节点、第一名逐项比较，按差的绝对值排序。
fn explain_cut(
    prepared: &BattleState,
    base: &RootEvalBaseline,
    ref_states: &[BattleState],
    e: &RefEvent,
    mode: EvalMode,
) -> Option<String> {
    let (rs, rt) = breakdown(&ref_states[e.k as usize], base, mode, e.k as usize);
    let mut out = String::new();
    for (tag, acts) in [("入围线", e.cutoff_actions.as_ref()), ("第一名", e.best_actions.as_ref())] {
        let Some(acts) = acts else { continue };
        let acts: Vec<PlannedAction> = serde_json::from_value(acts.clone()).ok()?;
        let st = crate::audit::walk(prepared, &acts).ok()?.pop()?;
        let (os, ot) = breakdown(&st, base, mode, acts.len());
        let mut diffs: Vec<(&str, f64)> = rt
            .iter()
            .filter_map(|&(n, v)| ot.iter().find(|(m, _)| *m == n).map(|&(_, w)| (n, v - w)))
            .filter(|(_, d)| d.abs() >= 1.0)
            .collect();
        diffs.sort_by(|a, b| b.1.abs().total_cmp(&a.1.abs()));
        let hp = |s: &BattleState| {
            let enemies: i32 = s.creatures.iter().filter(|c| c.monster_id.is_some() && c.current_hp > 0).map(|c| c.current_hp).sum();
            format!("生命 {} 格挡 {} 敌总血 {}", s.player.current_hp, s.player.block, enemies)
        };
        out.push_str(&format!(
            "\n          参照 {}（{}） vs {} {}（{}），差 {}：{}",
            fmt_score(rs),
            hp(&ref_states[e.k as usize]),
            tag,
            fmt_score(os),
            hp(&st),
            fmt_score(rs - os),
            diffs.iter().take(6).map(|(n, d)| format!("{n} {}", fmt_score(*d))).collect::<Vec<_>>().join("、")
        ));
    }
    (!out.is_empty()).then_some(out)
}

pub fn run(args: &[String]) -> Result<(), String> {
    let mut input = None;
    let mut cli = crate::policy::CliOverrides::default();
    let mut policy_file = None;
    let mut reference = None;
    let mut name = None;
    let mut refine_turns = 0usize;
    let mut json_out = None;
    let mut all_passes = false;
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
            "--refine-turns" => refine_turns = crate::parse_num(a, it.next())?,
            "--json-out" => json_out = Some(it.next().ok_or("--json-out 后面缺少文件路径")?.clone()),
            "--all-passes" => all_passes = true,
            s if s.starts_with('-') => return Err(format!("trace-ref 不认识的参数: {s}\n\n{USAGE}")),
            s if input.is_none() => input = Some(s.to_owned()),
            s => return Err(format!("多余的参数: {s}")),
        }
    }
    let input = input.ok_or_else(|| format!("需要场景或根状态文件\n\n{USAGE}"))?;
    let reference = reference.ok_or_else(|| format!("需要 --reference\n\n{USAGE}"))?;
    let name = name.unwrap_or_else(|| {
        std::path::Path::new(&input).file_stem().map(|s| s.to_string_lossy().into_owned()).unwrap_or_default()
    });
    if cli.dop.is_some_and(|d| d != 1) {
        eprintln!("trace-ref 只在并行度 1 下有意义，--dop 改为 1");
    }
    cli.dop = Some(1);
    let (policy, _) = crate::policy::resolve(crate::bench::bench_base_policy(), policy_file.as_deref(), &cli)?;
    let root = crate::load_root(&input)?;
    let actions = crate::load_actions(&reference, &name)?;
    let points = reference_points(&root, &actions)?;
    let of_points = reference_points_order_free(&root, &actions)?;
    let prepared = sts2_search::coordinator::prepare_root_for_search(&root, &sts2_content::Sts2Content).unwrap_or_else(|| root.clone());
    let ref_states = crate::audit::walk(&prepared, &actions)?;
    let base = RootEvalBaseline::from_state_with_policy(&prepared, &sts2_content::Sts2Content, &policy);
    let steps: Vec<RefStep> = points
        .iter()
        .map(|(h, p)| RefStep {
            k: p.k as usize,
            turn: p.turn,
            boundary: p.boundary,
            hash: format!("{:032x}", h.0),
            action: (p.k > 0).then(|| describe(&actions[p.k as usize - 1])),
        })
        .collect();
    let reference_turns = points.last().map_or(0, |(_, p)| p.turn);

    ref_trace::install(&points);
    ref_trace::install_order_free(&of_points);
    let solved = crate::refine::solve(&root, &policy, refine_turns, MetricKind::V2);
    let report = ref_trace::take().unwrap_or_default();
    let solved = solved?;

    let mut by_pass: BTreeMap<u32, Vec<&RefEvent>> = BTreeMap::new();
    for e in &report.events {
        by_pass.entry(e.pass).or_default().push(e);
    }
    let mut passes = Vec::new();
    for (i, label) in report.passes.iter().enumerate() {
        let evs = by_pass.get(&(i as u32)).cloned().unwrap_or_default();
        if evs.is_empty() && !all_passes {
            continue;
        }
        let mut p = summarize_pass_both(i as u32, label, &evs, &steps);
        if let Some(e) = p.cut_event.as_ref() {
            p.explain = explain_cut(&prepared, &base, &ref_states, e, mode_of(label));
        }
        passes.push(p);
    }

    println!(
        "{name}: 参照 {} 个动作、{} 个回合边界；本次求解 {}（终局生命 {}），节点 {}，共 {} 趟，参照相关事件 {} 条{}",
        actions.len(),
        reference_turns + 1,
        if solved.final_outcome.metric_won { "胜" } else { "负" },
        solved.final_outcome.final_hp,
        solved.nodes_total,
        report.passes.len() - 1,
        report.events.len(),
        if report.dropped_events > 0 { format!("（丢弃 {} 条）", report.dropped_events) } else { String::new() }
    );
    let line: Vec<String> = points
        .iter()
        .filter(|(_, p)| p.boundary)
        .map(|(_, p)| {
            let st = &ref_states[p.k as usize];
            let enemies: i32 = st.creatures.iter().filter(|c| c.monster_id.is_some() && c.current_hp > 0).map(|c| c.current_hp).sum();
            format!("{}:{}/{}", p.turn + 1, st.player.current_hp, enemies)
        })
        .collect();
    println!("  参照各回合开头 回合:生命/敌总血  {}", line.join("  "));
    for p in &passes {
        println!(
            "  趟 {:>2} [{}] 事件 {:>5}：参照回合边界保住到第 {} 回合开头{}",
            p.pass,
            p.label,
            p.events,
            p.kept_through_turn.map_or("（起点不在参照上）".to_owned(), |t| (t + 1).to_string()),
            p.loss.as_ref().map(|l| format!("\n        {l}")).unwrap_or_default()
        );
        if p.equiv_kept_through_turn != p.kept_through_turn || p.equiv_loss != p.loss {
            println!(
                "        〔等价认点〕保住到第 {} 回合开头{}",
                p.equiv_kept_through_turn.map_or("（起点不在参照上）".to_owned(), |t| (t + 1).to_string()),
                p.equiv_loss.as_ref().map(|l| format!("：{l}")).unwrap_or_default()
            );
        }
        if let Some(x) = &p.explain {
            println!("        分项（参照 − 对方，正数表示参照这一项更高）:{x}");
        }
    }
    if let Some(path) = json_out {
        let out = TraceOutput {
            name,
            reference_len: actions.len(),
            reference_turns,
            steps,
            passes,
            won: solved.final_outcome.metric_won,
            final_hp: solved.final_outcome.final_hp,
            report,
        };
        let text = serde_json::to_string(&out).map_err(|e| format!("序列化失败: {e}"))?;
        std::fs::write(&path, text + "\n").map_err(|e| format!("写入 {path}: {e}"))?;
    }
    Ok(())
}


pub const SCORE_PARTS_USAGE: &str = "\
用法:
  sts2 score-parts <scenario.json|root.json> --a <动作.json> --ka K --b <动作.json> --kb K
                   [--mode Balanced|SetupAndSurvival|Offense] [--policy <策略.json>]

  两条路线（PlannedAction 数组）各走到第 K 个动作后的局面，按搜索用的准备后根与束排名分逐项拆开
  （同 trace-ref 的分项，药水机会成本按 0 计），输出 JSON：两边的总分、各分项、生命 / 格挡 / 能量 / 敌总血。
  诊断用：回合内截断没有入围线节点的动作序列，可拿另一条在同一回合同一深度的路线来比。
";

/// `sts2 score-parts`：两条路线各自某一前缀局面的束排名分分项（诊断用）。
pub fn score_parts(args: &[String]) -> Result<(), String> {
    let mut input = None;
    let (mut a, mut b, mut ka, mut kb) = (None, None, None, None);
    let mut mode = EvalMode::Balanced;
    let mut policy_file = None;
    let mut it = args.iter();
    while let Some(x) = it.next() {
        match x.as_str() {
            "-h" | "--help" => {
                print!("{SCORE_PARTS_USAGE}");
                return Ok(());
            }
            "--a" => a = Some(it.next().ok_or("--a 后面缺少文件")?.clone()),
            "--b" => b = Some(it.next().ok_or("--b 后面缺少文件")?.clone()),
            "--ka" => ka = Some(crate::parse_num::<usize>(x, it.next())?),
            "--kb" => kb = Some(crate::parse_num::<usize>(x, it.next())?),
            "--mode" => mode = mode_of(it.next().ok_or("--mode 后面缺少模式")?),
            "--policy" => policy_file = Some(it.next().ok_or("--policy 后面缺少文件路径")?.clone()),
            s if s.starts_with('-') => return Err(format!("score-parts 不认识的参数: {s}\n\n{SCORE_PARTS_USAGE}")),
            s if input.is_none() => input = Some(s.to_owned()),
            s => return Err(format!("多余的参数: {s}")),
        }
    }
    let input = input.ok_or_else(|| format!("需要场景或根状态文件\n\n{SCORE_PARTS_USAGE}"))?;
    let (policy, _) = crate::policy::resolve(crate::bench::bench_base_policy(), policy_file.as_deref(), &crate::policy::CliOverrides::default())?;
    let root = crate::load_root(&input)?;
    let prepared = sts2_search::coordinator::prepare_root_for_search(&root, &sts2_content::Sts2Content).unwrap_or_else(|| root.clone());
    let base = RootEvalBaseline::from_state_with_policy(&prepared, &sts2_content::Sts2Content, &policy);
    let mut sides = Vec::new();
    for (path, k) in [(a.ok_or("缺 --a")?, ka.ok_or("缺 --ka")?), (b.ok_or("缺 --b")?, kb.ok_or("缺 --kb")?)] {
        let acts = crate::load_actions(&path, "")?;
        if k > acts.len() {
            return Err(format!("{path}: 只有 {} 个动作，--k {k} 越界", acts.len()));
        }
        let st = crate::audit::walk(&prepared, &acts[..k])?.pop().ok_or("回放失败")?;
        let (total, parts) = breakdown(&st, &base, mode, k);
        let enemies: i32 = st.creatures.iter().filter(|c| c.monster_id.is_some() && c.current_hp > 0).map(|c| c.current_hp).sum();
        let parts: serde_json::Map<String, serde_json::Value> = parts.iter().map(|(n, v)| ((*n).to_owned(), serde_json::json!(v))).collect();
        sides.push(serde_json::json!({
            "k": k, "total": total, "parts": parts, "hp": st.player.current_hp, "block": st.player.block,
            "energy": st.player.energy, "hand": st.player.hand.len(), "enemyHp": enemies,
        }));
    }
    println!("{}", serde_json::json!({ "a": sides[0], "b": sides[1] }));
    Ok(())
}

#[cfg(test)]
mod tests {
    use super::*;
    use sts2_search::SearchPolicy;
    use sts2_search::eval::compute_beam_rank_score_with_centi;

    fn scenario_root(rel: &str) -> BattleState {
        let path = format!("{}/../{rel}", env!("CARGO_MANIFEST_DIR"));
        let sc: crate::scenario::Scenario = serde_json::from_slice(&std::fs::read(&path).unwrap()).unwrap();
        crate::scenario::build(&sc).unwrap()
    }

    #[test]
    fn breakdown_matches_beam_rank_score_bitwise() {
        let root = scenario_root("scenarios/silent-two-enemies.json");
        let policy = SearchPolicy { beam_width: 6, max_nodes: 2000, time_budget_ms: 0, ..Default::default() };
        let solved = crate::refine::solve(&root, &policy, 0, MetricKind::V2).unwrap();
        let prepared = sts2_search::coordinator::prepare_root_for_search(&root, &sts2_content::Sts2Content).unwrap_or_else(|| root.clone());
        let base = RootEvalBaseline::from_state_with_policy(&prepared, &sts2_content::Sts2Content, &policy);
        let states = crate::audit::walk(&prepared, &solved.actions).unwrap();
        let mut checked = 0;
        for (k, st) in states.iter().enumerate() {
            let c = &sts2_content::Sts2Content;
            let fast = evaluate_fast(st, c, &base, None);
            let full = evaluate_full_details(st, c, &fast, &base);
            for mode in [EvalMode::Balanced, EvalMode::SetupAndSurvival, EvalMode::Offense] {
                let want = compute_beam_rank_score_with_centi(&fast, &full, &base, false, false, None, mode, 0, k as u16);
                let (got, terms) = beam_rank_score_breakdown(&fast, &full, &base, mode, 0, k as u16);
                assert_eq!(got.to_bits(), want.to_bits(), "k={k} {mode:?}");
                if !terms.is_empty() {
                    // 前 18 项按原式次序相加就是分数（之后的三项是生命项的拆分）
                    let mut s = terms[0].1;
                    for &(_, v) in &terms[1..18] {
                        s += v;
                    }
                    assert_eq!(s.to_bits(), want.to_bits(), "k={k} {mode:?}");
                    checked += 1;
                }
            }
        }
        assert!(checked > 0);
    }

    #[test]
    fn order_free_hash_merges_play_order_permutations() {
        // 先防御后打击 与 先打击后防御：弃牌堆次序不同 → 精确哈希不同，顺序无关哈希相同
        let root = scenario_root("scenarios/silent-two-enemies.json");
        let prepared = sts2_search::coordinator::prepare_root_for_search(&root, &sts2_content::Sts2Content).unwrap_or_else(|| root.clone());
        let name_of = |h: u32| -> String {
            let c = prepared.cards.iter().find(|c| c.handle.0 == h).unwrap();
            format!("{:?}", c.id)
        };
        let hand: Vec<u32> = prepared.player.hand.iter().map(|h| h.0).collect();
        let strike = hand.iter().copied().find(|&h| name_of(h).contains("Strike")).expect("手里有打击");
        let defend = hand.iter().copied().find(|&h| name_of(h).contains("Defend")).expect("手里有防御");
        let enemy = prepared.enemy_handles[0].0 as i32;
        let s = PlannedAction::PlayCard { card_handle: strike as i32, target_handle: Some(enemy), choices: None };
        let d = PlannedAction::PlayCard { card_handle: defend as i32, target_handle: None, choices: None };
        let a = crate::audit::walk(&prepared, &[d.clone(), s.clone()]).unwrap().pop().unwrap();
        let b = crate::audit::walk(&prepared, &[s, d]).unwrap().pop().unwrap();
        assert_ne!(hash_canonical_key(&a), hash_canonical_key(&b), "精确哈希按弃牌堆次序区分");
        assert_eq!(hash_order_free_key(&a), hash_order_free_key(&b));
        // 不同局面仍不同
        assert_ne!(hash_order_free_key(&a), hash_order_free_key(&prepared));
    }

    #[test]
    fn own_route_is_kept_to_the_end() {
        // 拿搜索自己的路线当参照：每一个回合边界都应保住，终局作为终局候选出现
        let root = scenario_root("scenarios/silent-two-enemies.json");
        let policy = SearchPolicy { beam_width: 6, max_nodes: 2000, time_budget_ms: 0, ..Default::default() };
        let solved = crate::refine::solve(&root, &policy, 0, MetricKind::V2).unwrap();
        assert!(solved.final_outcome.metric_won);
        let points = reference_points(&root, &solved.actions).unwrap();
        ref_trace::install(&points);
        let again = crate::refine::solve(&root, &policy, 0, MetricKind::V2);
        let report = ref_trace::take().unwrap();
        let again = again.unwrap();
        // 诊断不改变搜索
        assert_eq!(again.actions, solved.actions);
        assert_eq!(again.nodes_total, solved.nodes_total);
        let steps: Vec<RefStep> = points
            .iter()
            .map(|(h, p)| RefStep { k: p.k as usize, turn: p.turn, boundary: p.boundary, hash: format!("{:032x}", h.0), action: None })
            .collect();
        let evs: Vec<&RefEvent> = report.events.iter().collect();
        assert!(evs.iter().any(|e| e.stage == "genTerminal" && e.k as usize == solved.actions.len()));
        let last_pass = evs.iter().map(|e| e.pass).max().unwrap();
        let mine: Vec<&RefEvent> = evs.iter().copied().filter(|e| e.pass == last_pass).collect();
        let s = summarize_pass(last_pass, "t", &mine, &steps);
        assert!(s.loss.as_deref().is_some_and(|l| l.contains("终局")), "{:?}", s.loss);
    }
}
