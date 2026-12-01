//! `sts2 pricing-pool`：实验 P（`docs/SPEED-CEILING-EXPERIMENTS-2026-12-01.md`）。
//!
//! 一根：缺省定价下搜一次，同时用 `sts2_search::victory_pool` 收集见过的全部胜利终局；
//! 回放每条，取资源向量（终局生命、各栏开战药水是否还在、最大生命、金币），去掉被支配的，
//! 按缺省定价的目标值留前 `--cap` 条。然后对 7 种定价各做两件事：
//! 「重排」= 从这份非支配集里按该定价挑最好的；「重解」= 用该定价重新搜一次。
//! 两者都按该定价回放重算求解器目标值 V（`metricV2.solverObjectiveCenti`）。

use serde_json::{Value, json};
use sts2_content::Sts2Content;
use sts2_kernel::{BattleState, StepOutcome};
use sts2_search::eval::RootEvalBaseline;
use sts2_search::{PlannedAction, SearchPolicy};

use crate::outcome::{self, MetricCtx, MetricKind};

pub const USAGE: &str = "\
用法:
  sts2 pricing-pool <root.json> --policy <策略.json> [--boss-policy <策略.json>] [--cap 64] [--no-resolve] -o <结果.json>

  缺省定价（策略文件里的定价）下搜一次并收集胜利终局的非支配集，再对 7 种定价比较「重排」与「重解」。
  定价：pot0 / pot0.5 / pot1（= 缺省）/ pot2 / pot4（开战每栏药价乘倍数，终局首领的每瓶药价、补给抵扣下限、
  掉落抵扣同乘）、rest70（生命价值整表在 70% 最大生命以上持平）、dying30（30% 最大生命以下每点价值 ×3）。
  --no-resolve 只做重排（不重新求解）。
  --extra-pool-pricing NAME  补救试验：另按定价 NAME 各搜一次（可重复），胜利终局并进同一个池再筛选、重排。
  --force-paid-potion-pass   补救试验：建池的搜索（缺省定价那次与 --extra-pool-pricing 的各次）里付费药第二段
                             不看药价门、总是跑（sts2_search::coordinator::set_force_paid_potion_pass）；
                             「重解」照常（不强制）。
";

struct Cand {
    actions: Vec<PlannedAction>,
    final_hp: i32,
    max_hp: i32,
    gold: i32,
    present: Vec<bool>,
    hp_lost: i32,
    pass: u32,
}

/// 回放：终局状态与是否获胜。
fn replay(root: &BattleState, actions: &[PlannedAction]) -> (BattleState, bool) {
    let mut s = root.clone();
    let mut won = false;
    for a in actions {
        match outcome::apply(&mut s, a) {
            Ok(StepOutcome::CombatEnded { won: w }) => {
                won = w;
                break;
            }
            Ok(_) => {}
            Err(_) => break,
        }
    }
    (s, won)
}

/// a 被 b 支配：各项都不好于 b，且至少一项更差。
fn dominated_by(a: &Cand, b: &Cand) -> bool {
    let mut strictly = false;
    let mut cmp = |x: i32, y: i32| -> bool {
        if x > y {
            return false;
        }
        if x < y {
            strictly = true;
        }
        true
    };
    if !cmp(a.final_hp, b.final_hp) || !cmp(a.max_hp, b.max_hp) || !cmp(a.gold, b.gold) {
        return false;
    }
    for (pa, pb) in a.present.iter().zip(&b.present) {
        if !cmp(i32::from(*pa), i32::from(*pb)) {
            return false;
        }
    }
    strictly
}

fn same_vector(a: &Cand, b: &Cand) -> bool {
    a.final_hp == b.final_hp && a.max_hp == b.max_hp && a.gold == b.gold && a.present == b.present
}

fn objective(root: &BattleState, ctx: &MetricCtx, c: &Cand) -> i64 {
    let f = outcome::evaluate_with(root, ctx, &c.actions, true, c.hp_lost);
    f.metric_v2.map_or(i64::MIN, |m| m.solver_objective_centi)
}

/// 7 种定价的策略覆盖（相对 `pol`）。返回（名字，覆盖 JSON；None = 原样）。
fn variants(root: &BattleState, pol: &SearchPolicy) -> Vec<(&'static str, Option<Value>)> {
    let base = RootEvalBaseline::from_state_with_policy(root, &Sts2Content, pol);
    let s = base.pricing.hp_scale(base.boss_hp_relief);
    let pr = &pol.pricing;
    let slots: Vec<Option<i32>> = (0..root.player.potion_slots.len().min(16))
        .map(|i| root.player.potion_slots[i].map(|_| i32::from(base.root_slot_costs[i].max(0))))
        .collect();
    let pot = |k: f64| -> Value {
        let scale = |x: i32| -> i32 { (f64::from(x) * k).round() as i32 };
        json!({"pricing": {
            "potionSlotCost": slots.iter().map(|c| c.map(scale)).collect::<Vec<_>>(),
            "runEndingPotionCenti": scale(pr.run_ending_potion_centi),
            "replacedPotionFloorCenti": scale(pr.replaced_potion_floor_centi),
            "potionRewardCredit": scale(pr.potion_reward_credit),
        }})
    };
    let mhp = root.player.max_hp.max(1);
    let rest_cap = mhp * 7 / 10;
    let dying_cap = mhp * 3 / 10;
    let rest: Vec<i32> = (0..=mhp).map(|h| s * h.min(rest_cap)).collect();
    let dying: Vec<i32> = (0..=mhp).map(|h| s * h + 2 * s * h.min(dying_cap)).collect();
    vec![
        ("pot0", Some(pot(0.0))),
        ("pot0.5", Some(pot(0.5))),
        ("pot1", None),
        ("pot2", Some(pot(2.0))),
        ("pot4", Some(pot(4.0))),
        ("rest70", Some(json!({"pricing": {"hpValueTableCenti": rest}}))),
        ("dying30", Some(json!({"pricing": {"hpValueTableCenti": dying}}))),
    ]
}

pub fn pricing_pool(args: &[String]) -> Result<(), String> {
    let mut input = None;
    let mut policy_file = None;
    let mut boss_file = None;
    let mut cap = 64usize;
    let mut resolve = true;
    let mut extra_pool: Vec<String> = Vec::new();
    let mut force_b = false;
    let mut output = None;
    let mut it = args.iter();
    while let Some(a) = it.next() {
        match a.as_str() {
            "-h" | "--help" => {
                print!("{USAGE}");
                return Ok(());
            }
            "--policy" => policy_file = Some(it.next().ok_or("--policy 后面缺少文件")?.clone()),
            "--boss-policy" => boss_file = Some(it.next().ok_or("--boss-policy 后面缺少文件")?.clone()),
            "--cap" => cap = crate::parse_num(a, it.next())?,
            "--no-resolve" => resolve = false,
            "--extra-pool-pricing" => extra_pool.push(it.next().ok_or("--extra-pool-pricing 后面缺少定价名")?.clone()),
            "--force-paid-potion-pass" => force_b = true,
            "-o" => output = Some(it.next().ok_or("-o 后面缺少文件")?.clone()),
            s if s.starts_with('-') => return Err(format!("pricing-pool 不认识的参数: {s}\n\n{USAGE}")),
            s => input = Some(s.to_owned()),
        }
    }
    let input = input.ok_or_else(|| format!("需要根状态文件\n\n{USAGE}"))?;
    let cli = crate::policy::CliOverrides::default();
    let (policy, _) = crate::policy::resolve(crate::bench::bench_base_policy(), policy_file.as_deref(), &cli)?;
    let boss = match &boss_file {
        Some(f) => Some(crate::policy::resolve(crate::bench::bench_base_policy(), Some(f), &cli)?.0),
        None => None,
    };
    let root = crate::load_root(&input)?;
    let (pol, used_boss) = crate::bench::pick_policy(&root, &policy, boss.as_ref());
    let pol = pol.clone();

    // 1. 缺省定价下搜一次并收集（建池的搜索按需强制 B 段，重解之前关掉）
    sts2_search::coordinator::set_force_paid_potion_pass(force_b);
    sts2_search::victory_pool::install();
    let solved = crate::refine::solve(&root, &pol, 0, MetricKind::V2);
    let (mut pool, mut hook_calls) = sts2_search::victory_pool::take().unwrap_or_default();
    // 补救试验：再按别的定价各搜一次，把胜利终局并进同一个池（按定价名取 variants 里的覆盖）
    let mut extra_nodes = 0usize;
    for name in &extra_pool {
        let over = variants(&root, &pol)
            .into_iter()
            .find(|(n, _)| n == name)
            .ok_or_else(|| format!("没有定价 {name}"))?
            .1;
        let pv = match &over {
            Some(o) => crate::policy::apply_overrides(pol.clone(), o)?,
            None => pol.clone(),
        };
        sts2_search::victory_pool::install();
        let r = crate::refine::solve(&root, &pv, 0, MetricKind::V2);
        let (more, calls) = sts2_search::victory_pool::take().unwrap_or_default();
        extra_nodes += r?.nodes_total;
        hook_calls += calls;
        pool.extend(more);
    }
    sts2_search::coordinator::set_force_paid_potion_pass(false);
    let solved = solved?;
    let pool_raw = pool.len();

    // 2. 回放、取资源向量
    let start_slots: Vec<Option<sts2_types::PotionId>> = root.player.potion_slots.iter().copied().collect();
    let mut cands: Vec<Cand> = Vec::new();
    let mut replay_fail = 0usize;
    for e in pool {
        let (end, won) = replay(&root, &e.actions);
        if !won {
            replay_fail += 1;
            continue;
        }
        let present = start_slots
            .iter()
            .enumerate()
            .filter(|(_, p)| p.is_some())
            .map(|(i, p)| end.player.potion_slots.get(i).copied().flatten() == *p)
            .collect();
        cands.push(Cand {
            final_hp: end.player.current_hp,
            max_hp: end.player.max_hp,
            gold: end.player.gold,
            present,
            hp_lost: end.player.cumulative_hp_lost - root.player.cumulative_hp_lost,
            actions: e.actions,
            pass: e.pass,
        });
    }
    let won_distinct = cands.len();
    // 非支配筛选（同一向量只留第一条）
    let mut keep = vec![true; cands.len()];
    for i in 0..cands.len() {
        for j in 0..cands.len() {
            if i == j || !keep[j] {
                continue;
            }
            if dominated_by(&cands[i], &cands[j]) || (j < i && same_vector(&cands[i], &cands[j])) {
                keep[i] = false;
                break;
            }
        }
    }
    let all: Vec<Cand> = cands;
    let default_ctx = MetricCtx::new(&root, &pol);
    let mut nd: Vec<(i64, usize)> = all
        .iter()
        .enumerate()
        .filter(|(i, _)| keep[*i])
        .map(|(i, c)| (objective(&root, &default_ctx, c), i))
        .collect();
    let nd_size = nd.len();
    nd.sort_by(|a, b| b.0.cmp(&a.0).then(a.1.cmp(&b.1)));
    nd.truncate(cap);
    let pool_idx: Vec<usize> = nd.iter().map(|x| x.1).collect();
    let mut potion_combos: Vec<Vec<bool>> = pool_idx.iter().map(|&i| all[i].present.clone()).collect();
    potion_combos.sort();
    potion_combos.dedup();

    let main_fin = &solved.final_outcome;
    let main_obj = main_fin.metric_v2.as_ref().map_or(i64::MIN, |m| m.solver_objective_centi);

    // 3. 各定价
    let mut rows = Vec::new();
    for (name, over) in variants(&root, &pol) {
        let pv = match &over {
            Some(o) => crate::policy::apply_overrides(pol.clone(), o)?,
            None => pol.clone(),
        };
        let ctx = MetricCtx::new(&root, &pv);
        let mut best: Option<(i64, usize)> = None;
        for &i in &pool_idx {
            let v = objective(&root, &ctx, &all[i]);
            if best.is_none_or(|(b, _)| v > b) {
                best = Some((v, i));
            }
        }
        // 对照：不做支配筛选与上限、在全部胜利终局里挑
        let mut best_all: Option<i64> = None;
        for c in &all {
            let v = objective(&root, &ctx, c);
            if best_all.is_none_or(|b| v > b) {
                best_all = Some(v);
            }
        }
        // 缺省搜索选中的那条在该定价下的值
        let main_here = outcome::evaluate_with(&root, &ctx, &solved.actions, solved.claimed_won, solved.claimed_hp_lost)
            .metric_v2
            .map_or(i64::MIN, |m| m.solver_objective_centi);
        let mut row = json!({
            "pricing": name,
            "rerankObjective": best.map(|b| b.0),
            "rerankPotionsPresent": best.map(|b| all[b.1].present.clone()),
            "rerankFinalHp": best.map(|b| all[b.1].final_hp),
            "rerankAllObjective": best_all,
            "defaultPickObjective": if main_fin.metric_won { Some(main_here) } else { None },
        });
        if resolve {
            let rs = crate::refine::solve(&root, &pv, 0, MetricKind::V2)?;
            let f = &rs.final_outcome;
            let (end, _) = replay(&root, &rs.actions);
            let present: Vec<bool> = start_slots
                .iter()
                .enumerate()
                .filter(|(_, p)| p.is_some())
                .map(|(i, p)| end.player.potion_slots.get(i).copied().flatten() == *p)
                .collect();
            let m = row.as_object_mut().expect("对象");
            m.insert("resolveWon".into(), f.metric_won.into());
            m.insert(
                "resolveObjective".into(),
                f.metric_v2.as_ref().map(|m| m.solver_objective_centi).into(),
            );
            m.insert("resolveFinalHp".into(), f.final_hp.into());
            m.insert("resolvePotionsPresent".into(), json!(present));
            m.insert("resolveNodes".into(), rs.nodes_total.into());
            m.insert("resolveTransitions".into(), rs.transition_count_total.into());
            m.insert("resolveElapsedMs".into(), rs.elapsed_ms_total.into());
            // 重解的路线在不在缺省搜索见过的胜利终局里（按资源向量）
            let in_pool = all.iter().any(|c| {
                c.final_hp == end.player.current_hp
                    && c.max_hp == end.player.max_hp
                    && c.gold == end.player.gold
                    && c.present == present
            });
            m.insert("resolveVectorSeenInDefaultSearch".into(), in_pool.into());
            // 重解路线按缺省定价的值：比缺省搜索选中的还好，说明缺省搜索漏的是「本来就更好」的路线
            let back = outcome::evaluate_with(&root, &default_ctx, &rs.actions, rs.claimed_won, rs.claimed_hp_lost);
            m.insert(
                "resolveDefaultObjective".into(),
                back.metric_v2.map(|m| m.solver_objective_centi).into(),
            );
            m.insert("resolveActions".into(), json!(rs.actions));
        }
        rows.push(row);
    }

    let out = json!({
        "root": input,
        "bossPolicy": used_boss,
        "startHp": root.player.current_hp,
        "startMaxHp": root.player.max_hp,
        "startPotions": start_slots.iter().filter(|p| p.is_some()).count(),
        "default": {
            "won": main_fin.metric_won,
            "objective": main_obj,
            "nodes": solved.nodes_total,
            "transitions": solved.transition_count_total,
            "elapsedMs": solved.elapsed_ms_total,
            "actions": solved.actions,
        },
        "pool": {
            "extraPoolPricings": extra_pool,
            "extraPoolNodes": extra_nodes,
            "forcePaidPotionPass": force_b,
            "hookCalls": hook_calls,
            "distinctKeys": pool_raw,
            "replayFailed": replay_fail,
            "wonDistinctVectors": won_distinct,
            "nonDominated": nd_size,
            "kept": pool_idx.len(),
            "potionCombos": potion_combos.len(),
            "passesOfKept": pool_idx.iter().map(|&i| all[i].pass).collect::<Vec<_>>(),
        },
        "variants": rows,
    });
    let text = serde_json::to_string_pretty(&out).map_err(|e| e.to_string())?;
    match output {
        Some(p) => std::fs::write(&p, text + "\n").map_err(|e| format!("写入 {p}: {e}"))?,
        None => println!("{text}"),
    }
    Ok(())
}
