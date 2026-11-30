//! `sts2 potion-marginal`：药水的边际价值。对每个根、开战时持有的每一瓶药，分别求解
//! 「正常」与「禁用这瓶」（`potion_directives` 把那个栏位设为 `Disabled`），另加一次「开战药水全部禁用」；
//! 每种情形按给出的几个束宽各求解一次（可带逐回合重解精修）。只出原始数据，汇总在
//! `tools/potion_marginal.py`。
//!
//! - 瓶装妖精是自动触发的，按栏位指令禁不掉，不参与（记在 `skipped`）。
//! - 「禁用」只管开战时那一栏里的那瓶药；战斗中生成的药不受影响（与内核的指令语义相同）。
//! - 每瓶药的价值取内核计价（`root_slot_costs`，与 v2 口径同源），档位由汇总脚本按价值归类。

use serde::Serialize;
use std::sync::atomic::{AtomicUsize, Ordering};
use std::sync::Mutex;
use sts2_kernel::BattleState;
use sts2_search::eval::{PotionSlotDirective, SolverPotionDirective};
use sts2_search::{PlannedAction, SearchPolicy};
use sts2_types::PotionId;

use crate::outcome::MetricKind;

pub const USAGE: &str = "\
用法:
  sts2 potion-marginal <路径...> --policy <策略.json> [--boss-policy <策略.json>] [--beams 96,64]
                       [--refine-turns N] [--force] [--jobs N] [--only <情形>[@栏位]] [--list] -o <结果.json>

  对每个根、开战时持有的每瓶药（瓶装妖精除外），按每个束宽求解：
    normal       不加指令
    disable      只把这一栏设为 Disabled
    allDisabled  开战药水所有栏位都设为 Disabled（战斗中生成的药不受影响）
    force        （--force 时）只把这一栏设为 Force
  --beams 覆盖策略文件的 beamWidth（逗号分隔，默认只用策略文件里的）；其余参数同 bench。
  --only V[@S]  只跑这一种情形（如 normal、disable@2、allDisabled），可重复；tools/potion_marginal.py
                用它一次只求解一个任务，以便给每个求解加墙钟上限、逐条落盘与续跑
  --list        不求解，只列出每根的药水（栏位、ID、内核计价）与房间信息
  --jobs N      同时求解数，默认 1。每个求解占几百 MB 到数 GB 内存，并发过多曾把整机内存跑满，
                建议不超过 2
  结果 JSON 每根列出药水（栏位、ID、内核计价）与每次求解的胜负、终局生命、v1/v2、
  开战药水里用掉了哪些栏位、节点数。汇总用 python3 -I tools/potion_marginal.py summary。
";

#[derive(Clone, Debug, Serialize)]
#[serde(rename_all = "camelCase")]
pub struct PotionInfo {
    pub slot: usize,
    pub id: PotionId,
    /// 内核计价（点生命）。
    pub value: i32,
}

#[derive(Clone, Debug, Serialize)]
#[serde(rename_all = "camelCase")]
pub struct Run {
    pub variant: &'static str,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub slot: Option<usize>,
    pub beam: usize,
    pub won: bool,
    pub final_hp: i32,
    pub adjusted_final_hp: i32,
    pub v2_centi: i64,
    pub v2_literal_centi: i64,
    /// 开战药水里终局已不在原栏的栏位（喝掉或自动触发）。
    pub consumed_slots: Vec<usize>,
    /// 动作里 UsePotion 用到的开战栏位（第一次用到该栏时那瓶就是开战的药）。
    pub used_root_slots: Vec<usize>,
    pub nodes_expanded: usize,
    pub replay_ok: bool,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub error: Option<String>,
}

#[derive(Clone, Debug, Serialize)]
#[serde(rename_all = "camelCase")]
pub struct RootResult {
    pub name: String,
    pub path: String,
    pub room_type: String,
    pub act_index: i32,
    pub boss_policy: bool,
    /// 求解器对这场的生命缩放（百分比：幕末首领 35、终局首领 20、其它 100）与是否「终局首领」
    /// （药水只按每瓶 0.5 点计）。汇总脚本按它把边际价值换成求解器的长期价值单位。
    pub hp_scale_percent: i32,
    pub run_ending: bool,
    pub start_hp: i32,
    pub max_hp: i32,
    pub potions: Vec<PotionInfo>,
    pub skipped: Vec<PotionInfo>,
    pub runs: Vec<Run>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub error: Option<String>,
}

#[derive(Clone, Debug, Serialize)]
#[serde(rename_all = "camelCase")]
pub struct Results {
    pub policy: serde_json::Value,
    pub policy_file: String,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub boss_policy: Option<serde_json::Value>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub boss_policy_file: Option<String>,
    pub beams: Vec<usize>,
    pub refine_turns: usize,
    pub force: bool,
    pub metric_version: u32,
    pub roots: Vec<RootResult>,
}

/// 一次求解的任务。
struct Task {
    root: usize,
    variant: &'static str,
    slot: Option<usize>,
    beam: usize,
}

fn directives(potions: &[PotionInfo], variant: &str, slot: Option<usize>) -> Vec<PotionSlotDirective> {
    let mk = |p: &PotionInfo, d| PotionSlotDirective { slot: p.slot, potion_id: p.id, directive: d };
    match variant {
        "disable" => potions.iter().filter(|p| Some(p.slot) == slot).map(|p| mk(p, SolverPotionDirective::Disabled)).collect(),
        "force" => potions.iter().filter(|p| Some(p.slot) == slot).map(|p| mk(p, SolverPotionDirective::Force)).collect(),
        "allDisabled" => potions.iter().map(|p| mk(p, SolverPotionDirective::Disabled)).collect(),
        _ => Vec::new(),
    }
}

/// UsePotion 用到的开战栏位：每个栏位第一次被用时，那瓶是开战的药（之后同栏可能是生成的）。
pub fn used_root_slots(actions: &[PlannedAction], root_slots: &[usize]) -> Vec<usize> {
    let mut seen = Vec::new();
    for a in actions {
        if let PlannedAction::UsePotion { potion_slot, .. } = a {
            if root_slots.contains(potion_slot) && !seen.contains(potion_slot) {
                seen.push(*potion_slot);
            }
        }
    }
    seen.sort_unstable();
    seen
}

fn run_task(state: &BattleState, potions: &[PotionInfo], policy: &SearchPolicy, t: &Task, refine_turns: usize) -> Run {
    let mut pol = policy.clone();
    pol.beam_width = t.beam;
    pol.potion_directives = directives(potions, t.variant, t.slot);
    let mut run = Run {
        variant: t.variant,
        slot: t.slot,
        beam: t.beam,
        won: false,
        final_hp: 0,
        adjusted_final_hp: 0,
        v2_centi: 0,
        v2_literal_centi: 0,
        consumed_slots: Vec::new(),
        used_root_slots: Vec::new(),
        nodes_expanded: 0,
        replay_ok: false,
        error: None,
    };
    match crate::refine::solve(state, &pol, refine_turns, MetricKind::V2) {
        Ok(s) => {
            let f = &s.final_outcome;
            run.won = f.metric_won;
            run.final_hp = f.final_hp;
            run.adjusted_final_hp = f.adjusted_final_hp;
            if let Some(m) = &f.metric_v2 {
                run.v2_centi = m.adjusted_centi;
                run.v2_literal_centi = m.literal_centi;
            }
            run.replay_ok = f.replay.ok;
            run.nodes_expanded = s.nodes_total;
            // 终局药水栏：沿最终路线回放一遍取（evaluate 已验证过能走通）
            let mut end = state.clone();
            for a in &s.actions {
                if crate::outcome::apply(&mut end, a).is_err() {
                    break;
                }
            }
            for p in potions {
                let g = end.player.combat_generated_potion_mask & (1u16 << p.slot) != 0;
                if g || end.player.potion_slots.get(p.slot).copied().flatten() != Some(p.id) {
                    run.consumed_slots.push(p.slot);
                }
            }
            let slots: Vec<usize> = potions.iter().map(|p| p.slot).collect();
            run.used_root_slots = used_root_slots(&s.actions, &slots);
            if !f.replay.ok {
                run.error = Some(f.replay.issues.join("; "));
            }
        }
        Err(e) => run.error = Some(e),
    }
    run
}

pub fn run(args: &[String]) -> Result<(), String> {
    let mut inputs = Vec::new();
    let mut output = None;
    let mut cli = crate::policy::CliOverrides::default();
    let mut policy_file = None;
    let mut boss_policy_file = None;
    let mut refine_turns = 0usize;
    let mut jobs = 1usize;
    let mut beams: Option<Vec<usize>> = None;
    let mut force = false;
    let mut only: Vec<(String, Option<usize>)> = Vec::new();
    let mut list = false;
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
            "--boss-policy" => boss_policy_file = Some(it.next().ok_or("--boss-policy 后面缺少文件路径")?.clone()),
            "--refine-turns" => refine_turns = crate::parse_num(a, it.next())?,
            "--jobs" => jobs = crate::parse_num::<usize>(a, it.next())?.max(1),
            "--force" => force = true,
            "--list" => list = true,
            "--only" => {
                let v = it.next().ok_or("--only 后面缺少情形")?;
                let (name, slot) = match v.split_once('@') {
                    Some((n, sl)) => (n.to_owned(), Some(sl.parse::<usize>().map_err(|_| format!("--only 栏位不是数字: {v}"))?)),
                    None => (v.clone(), None),
                };
                if !["normal", "disable", "force", "allDisabled"].contains(&name.as_str()) {
                    return Err(format!("--only 不认识的情形: {name}"));
                }
                only.push((name, slot));
            }
            "--beams" => {
                let v = it.next().ok_or("--beams 后面缺少束宽列表")?;
                beams = Some(
                    v.split(',')
                        .map(|x| x.trim().parse::<usize>().map_err(|_| format!("--beams 里不是数字: {x}")))
                        .collect::<Result<_, _>>()?,
                );
            }
            "-o" | "--output" => output = Some(it.next().ok_or("-o 后面缺少文件路径")?.clone()),
            s if s.starts_with('-') => return Err(format!("potion-marginal 不认识的参数: {s}\n\n{USAGE}")),
            s => inputs.push(s.to_owned()),
        }
    }
    let policy_file = policy_file.ok_or_else(|| format!("需要 --policy\n\n{USAGE}"))?;
    let output = output.ok_or_else(|| format!("需要 -o\n\n{USAGE}"))?;
    if !only.is_empty() && only.iter().any(|(n, _)| n == "force") {
        force = true;
    }
    let base = crate::bench::bench_base_policy();
    let (policy, policy_value) = crate::policy::resolve(base.clone(), Some(&policy_file), &cli)?;
    let boss = match &boss_policy_file {
        Some(f) => Some(crate::policy::resolve(base, Some(f), &cli)?),
        None => None,
    };
    let beams = beams.unwrap_or_else(|| vec![policy.beam_width]);
    let files = crate::bench::collect_files(&inputs)?;
    if files.is_empty() {
        return Err(format!("没有输入文件\n\n{USAGE}"));
    }

    // 载入根、列出药水与任务
    let mut roots: Vec<(RootResult, Option<BattleState>)> = Vec::new();
    for p in &files {
        let name = crate::bench::root_name(p);
        let path = p.display().to_string();
        let mut rr = RootResult {
            name,
            path: path.clone(),
            room_type: String::new(),
            act_index: 0,
            boss_policy: false,
            hp_scale_percent: 100,
            run_ending: false,
            start_hp: 0,
            max_hp: 0,
            potions: Vec::new(),
            skipped: Vec::new(),
            runs: Vec::new(),
            error: None,
        };
        match crate::load_root(&path) {
            Ok(st) => {
                let ctx = crate::outcome::MetricCtx::new(&st, &policy);
                for (slot, id, value) in crate::outcome::root_potions(&st, &ctx.base) {
                    let info = PotionInfo { slot, id, value };
                    if id == PotionId::FairyInABottle {
                        rr.skipped.push(info);
                    } else {
                        rr.potions.push(info);
                    }
                }
                rr.hp_scale_percent =
                    sts2_search::eval::ActEndingBossPolicy::persistent_hp_scale(ctx.base.boss_hp_relief);
                rr.run_ending = ctx.base.encounter_boss_hp_relief == sts2_search::eval::BossHpRelief::RunEnding;
                rr.room_type = format!("{:?}", st.static_ctx.room_type);
                rr.act_index = st.static_ctx.act_index;
                rr.boss_policy = boss.is_some() && st.static_ctx.room_type == sts2_types::RoomType::Boss;
                rr.start_hp = st.player.current_hp;
                rr.max_hp = st.player.max_hp;
                roots.push((rr, Some(st)));
            }
            Err(e) => {
                rr.error = Some(e);
                roots.push((rr, None));
            }
        }
    }
    let mut tasks = Vec::new();
    for (i, (rr, st)) in roots.iter().enumerate() {
        if st.is_none() || rr.potions.is_empty() {
            continue;
        }
        for &b in &beams {
            tasks.push(Task { root: i, variant: "normal", slot: None, beam: b });
            for p in &rr.potions {
                tasks.push(Task { root: i, variant: "disable", slot: Some(p.slot), beam: b });
                if force {
                    tasks.push(Task { root: i, variant: "force", slot: Some(p.slot), beam: b });
                }
            }
            if rr.potions.len() > 1 {
                tasks.push(Task { root: i, variant: "allDisabled", slot: None, beam: b });
            }
        }
    }
    if !only.is_empty() {
        tasks.retain(|t| only.iter().any(|(n, sl)| n == t.variant && *sl == t.slot));
    }
    if list {
        tasks.clear();
    }
    eprintln!("{} 根，{} 次求解（束宽 {:?}，逐回合重解 {}，同时 {} 个）", roots.len(), tasks.len(), beams, refine_turns, jobs);
    let next = AtomicUsize::new(0);
    let done = AtomicUsize::new(0);
    let results: Vec<Mutex<Option<Run>>> = tasks.iter().map(|_| Mutex::new(None)).collect();
    std::thread::scope(|sc| {
        for _ in 0..jobs.min(tasks.len().max(1)) {
            sc.spawn(|| loop {
                let i = next.fetch_add(1, Ordering::Relaxed);
                if i >= tasks.len() {
                    break;
                }
                let t = &tasks[i];
                let (rr, st) = &roots[t.root];
                let st = st.as_ref().expect("有任务的根都载入成功");
                let pol = if rr.boss_policy { &boss.as_ref().expect("首领策略").0 } else { &policy };
                let r = run_task(st, &rr.potions, pol, t, refine_turns);
                let n = done.fetch_add(1, Ordering::Relaxed) + 1;
                eprintln!(
                    "[{n}/{}] {} {}{} 束宽 {}: {} 终局 {} v2 {} 节点 {}{}",
                    tasks.len(),
                    rr.name,
                    t.variant,
                    t.slot.map(|s| format!("@{s}")).unwrap_or_default(),
                    t.beam,
                    if r.won { "胜" } else { "负" },
                    r.final_hp,
                    crate::outcome::fmt_centi(r.v2_centi),
                    r.nodes_expanded,
                    r.error.as_deref().map(|e| format!("  !! {e}")).unwrap_or_default()
                );
                *results[i].lock().unwrap_or_else(|e| e.into_inner()) = Some(r);
            });
        }
    });
    for (t, r) in tasks.iter().zip(results) {
        if let Some(r) = r.into_inner().unwrap_or_else(|e| e.into_inner()) {
            roots[t.root].0.runs.push(r);
        }
    }
    let out = Results {
        policy: policy_value,
        policy_file,
        boss_policy: boss.as_ref().map(|(_, v)| v.clone()),
        boss_policy_file,
        beams,
        refine_turns,
        force,
        metric_version: crate::outcome::METRIC_VERSION,
        roots: roots.into_iter().map(|(r, _)| r).collect(),
    };
    let text = serde_json::to_string_pretty(&out).map_err(|e| format!("序列化失败: {e}"))?;
    std::fs::write(&output, text + "\n").map_err(|e| format!("写入 {output}: {e}"))?;
    eprintln!("结果已写入 {output}");
    Ok(())
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn used_root_slots_counts_first_use_only() {
        let up = |s: usize| PlannedAction::UsePotion { potion_slot: s, potion_id: PotionId::FirePotion, target_handle: None, choices: None };
        let end = PlannedAction::EndTurn { choices: None };
        let a = vec![up(2), end.clone(), up(2), up(0), up(5)];
        assert_eq!(used_root_slots(&a, &[0, 1, 2]), [0, 2]);
        assert!(used_root_slots(&[end], &[0]).is_empty());
    }

    #[test]
    fn disable_directive_keeps_potion_unused() {
        // 注：q009-o037 在调试构建下会触发搜索内部的 debug_assert（rollout.rs，内核问题，发布构建不检查），这里换小场景
        let path = format!("{}/../scenarios/silent-two-enemies.json", env!("CARGO_MANIFEST_DIR"));
        let sc: crate::scenario::Scenario = serde_json::from_slice(&std::fs::read(&path).unwrap()).unwrap();
        let st = crate::scenario::build(&sc).unwrap();
        let ctx = crate::outcome::MetricCtx::new(&st, &SearchPolicy::default());
        let potions: Vec<PotionInfo> =
            crate::outcome::root_potions(&st, &ctx.base).into_iter().map(|(slot, id, value)| PotionInfo { slot, id, value }).collect();
        let pol = SearchPolicy { beam_width: 8, max_nodes: 4000, time_budget_ms: 0, ..Default::default() };
        let t = Task { root: 0, variant: "allDisabled", slot: None, beam: 8 };
        let r = run_task(&st, &potions, &pol, &t, 0);
        assert!(r.error.is_none(), "{:?}", r.error);
        assert!(r.used_root_slots.is_empty() && r.consumed_slots.is_empty(), "{:?}", r.used_root_slots);
        let t = Task { root: 0, variant: "force", slot: Some(potions[1].slot), beam: 8 };
        let r = run_task(&st, &potions, &pol, &t, 0);
        assert!(r.used_root_slots.contains(&potions[1].slot), "{:?}", r.used_root_slots);
        assert_eq!(directives(&potions, "disable", Some(potions[0].slot)).len(), 1);
        assert_eq!(directives(&potions, "allDisabled", None).len(), potions.len());
        assert!(directives(&potions, "normal", None).is_empty());
    }
}
