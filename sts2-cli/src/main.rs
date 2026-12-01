mod audit;
mod bench;
mod canonical;
mod compare;
mod diff_state;
mod marginal;
mod outcome;
mod policy;
mod refine;
mod scenario;
mod speed_ceiling;
mod solve_host;
mod step_host;
mod teacher;
mod trace_ref;

use std::process::ExitCode;
use sts2_content::Sts2Content;
use sts2_kernel::snapshot::{LiveStateJson, export_live_state, import_live_state};
use sts2_kernel::{BattleState, CardHandle};
use sts2_search::{InCombatSolveResponse, PlannedAction, SearchPolicy};
use sts2_types::{CardId, MonsterId, PotionId, PowerId, RelicId};

const USAGE: &str = "\
用法:
  sts2 info
  sts2 new <scenario.json> [-o <root.json>]
  sts2 solve <scenario.json|root.json|host-request.json> [--policy <策略.json>] [--boss-policy <策略.json>] [--beam N] [--nodes N] [--dop N]
             [--time-ms N] [--refine-turns N [--refine-mode serial|parallel] [--refine-lanes N] [--refine-lane-dop N]
             [--refine-openings K]] [--total-ms N [--main-share X] [--grace-ms N]] [--json]
  sts2 step <request.json>
  sts2 step-host <request.json>
  sts2 bench <路径...> [--policy <策略.json>] [--boss-policy <策略.json>] [--beam N] [--nodes N] [--dop N] [--time-ms N] [--refine-turns N] [--jobs N] [-o <results.json>]
  sts2 compare <base.json> <cand.json> [--exact]
  sts2 diff-state <a.json> <b.json> [--ignore <模式>]... [--ignore-file <文件>] [--max N] [--by-section] [--json] [--canonical]
  sts2 evaluate <scenario.json|root.json> --actions <文件> [--name 根名] [--policy <策略.json>]
  sts2 potion-marginal <路径...> --policy <策略.json> [--boss-policy <策略.json>] [--beams 96,64] [--refine-turns N] [--force] [--jobs N] -o <结果.json>
  sts2 audit-divergence <scenario.json|root.json> --reference <参照.json> [--name 根名] [--policy <策略.json>] [--tolerance N] [--no-refine] [--json-out <结果.json>]
  sts2 trace-ref <scenario.json|root.json> --reference <参照.json> [--name 根名] [--policy <策略.json>] [--refine-turns N] [--json-out <结果.json>]

  new      按场景建局，导出开战后的根状态（LiveStateJson）
  solve    求解；输入顶层同时有 deck 和 enemies 键视为场景，否则视为根状态
           --policy 是对 SearchPolicy::default() 的部分覆盖（JSON 对象，不认识的键报错），
           命令行显式给的 --beam/--nodes/--dop/--time-ms 再覆盖文件里的值；
           --refine-turns N 做逐回合重解精修（见 sts2 bench --help）；--time-ms 对主求解与每次重解各自生效，
           重解的时间不算在同一个预算里
           --refine-mode 默认 serial（原有语义）；parallel 为分轮并行重解，--refine-lanes 同时跑的路数（默认 4，上限 4），
           --refine-lane-dop 每路并行度（默认 1，结果可逐字复现），--refine-openings K 多开局候选（并行时默认 1），
           详见 docs/PARALLEL-REFINE-2026-12-01.md
           输入顶层有 liveState 视为宿主求解请求（同 solve-host 的导入；请求里 isNonFinalAct3Boss 为真时写进策略）
           --boss-policy F 首领房改用这份策略文件（同 bench）
           --total-ms N 总墙钟预算：主求解与逐回合重解共用（从根导入完成后开始算），主求解最多占 --main-share
           （默认 0.5；不重解时拿满），剩余时间逐次均分给重解，剩余不足 20 ms 不再开始新的重解；
           到 N + --grace-ms（默认 max(50, N/10)）时置取消标志硬停，交回手里最好的路线。给了它时 --time-ms 被忽略。
           --json 输出另带 timing（各段预算与墙钟、停止原因、是否硬停）
  step     请求为 {\"state\": <LiveStateJson>, \"actions\": [...]}，输出响应 JSON
  step-host  同 step，请求可另带 actIndex/mapCol/mapRow 写进静态上下文；响应另带 hostContext 与 derived.costs（各牌实际费用）
  bench    批跑一组场景/根状态；--time-ms 默认 0 = 不限时（sts2 bench --help）
  compare  对比两份 bench 结果（sts2 compare --help）
  diff-state  按字段路径比较两份状态或 step 响应；退出码 0 相同、1 有差异、2 出错（sts2 diff-state --help）
  evaluate  进程内回放一条动作序列，输出终局字段与 v1/v2 口径（sts2 evaluate --help）
  potion-marginal  药水边际价值：每瓶开战药水「正常 / 禁用这瓶 / 全部禁用」各求解一次（sts2 potion-marginal --help）
  audit-divergence  关键分歧步审计：沿参照路线逐前缀交给被审策略续解，找它在哪一步走偏（sts2 audit-divergence --help）
  score-parts 两条路线各自某一前缀局面的束排名分分项（sts2 score-parts --help）
  trace-ref  丢路诊断：报告参照路线（或同一局面）在搜索的每一趟、每一回合里的去留与原因（sts2 trace-ref --help）
  pricing-pool  实验 P：一次搜索的胜利终局非支配集按多种定价重排，对比逐定价重解（sts2 pricing-pool --help）
";

fn main() -> ExitCode {
    let args: Vec<String> = std::env::args().skip(1).collect();
    let result = match args.first().map(String::as_str) {
        None | Some("-h" | "--help" | "help") => {
            print!("{USAGE}");
            return ExitCode::SUCCESS;
        }
        Some("info") => cmd_info(&args[1..]),
        Some("new") => cmd_new(&args[1..]),
        Some("solve") => cmd_solve(&args[1..]),
        Some("step") => cmd_step(&args[1..]),
        Some("step-host") => step_host::cmd_step_host(&args[1..]),
        Some("solve-host") => solve_host::cmd_solve_host(&args[1..]),
        Some("bench") => bench::run(&args[1..]),
        Some("compare") => compare::run(&args[1..]),
        Some("audit-divergence") => audit::run(&args[1..]),
        Some("evaluate") => cmd_evaluate(&args[1..]),
        Some("potion-marginal") => marginal::run(&args[1..]),
        Some("teacher-convert") => teacher::run(&args[1..]),
        Some("trace-ref") => trace_ref::run(&args[1..]),
        Some("pricing-pool") => speed_ceiling::pricing_pool(&args[1..]),
        Some("score-parts") => trace_ref::score_parts(&args[1..]),
        // 退出码 0/1/2 自有约定，不走下面的统一错误处理。
        Some("diff-state") => return diff_state::main(&args[1..]),
        Some(other) => Err(format!("未知子命令: {other}\n\n{USAGE}")),
    };
    match result {
        Ok(()) => ExitCode::SUCCESS,
        Err(e) => {
            eprintln!("错误: {e}");
            ExitCode::FAILURE
        }
    }
}

fn cmd_info(args: &[String]) -> Result<(), String> {
    if !args.is_empty() {
        return Err(format!("info 不接受参数: {}", args.join(" ")));
    }
    println!("ABI 版本:     {}", sts2_combat_rs::ABI_VERSION);
    println!("支持游戏版本: v0.114.0");
    println!("卡牌 ID:      {}", CardId::COUNT);
    println!("能力 ID:      {}", PowerId::COUNT);
    println!("遗物 ID:      {}", RelicId::COUNT);
    println!("药水 ID:      {}", PotionId::COUNT);
    println!("怪物 ID:      {}", MonsterId::COUNT);
    Ok(())
}

fn cmd_new(args: &[String]) -> Result<(), String> {
    let mut input = None;
    let mut output = None;
    let mut it = args.iter();
    while let Some(a) = it.next() {
        match a.as_str() {
            "-o" | "--output" => output = Some(it.next().ok_or("-o 后面缺少文件路径")?.clone()),
            s if s.starts_with('-') => return Err(format!("new 不认识的参数: {s}")),
            s if input.is_none() => input = Some(s.to_owned()),
            s => return Err(format!("多余的参数: {s}")),
        }
    }
    let input = input.ok_or("new 需要场景文件路径")?;
    let sc: scenario::Scenario = serde_json::from_slice(&read_file(&input)?)
        .map_err(|e| format!("{input}: 场景 JSON 解析失败: {e}"))?;
    let state = scenario::build(&sc)?;
    let live = export_live_state(&state).map_err(|e| format!("导出根状态失败: {e}"))?;
    let text = serde_json::to_string_pretty(&live).map_err(|e| format!("序列化失败: {e}"))?;
    match output {
        Some(path) => std::fs::write(&path, text + "\n").map_err(|e| format!("写入 {path}: {e}"))?,
        None => println!("{text}"),
    }
    Ok(())
}

fn cmd_solve(args: &[String]) -> Result<(), String> {
    let mut input = None;
    let mut cli = policy::CliOverrides::default();
    let mut policy_file = None;
    let mut boss_policy_file = None;
    let mut as_json = false;
    let mut ropts = refine::RefineOpts::default();
    let mut total_ms: Option<u64> = None;
    let mut main_share = refine::DEFAULT_MAIN_SHARE;
    let mut grace_ms: Option<u64> = None;
    let mut it = args.iter();
    while let Some(a) = it.next() {
        if cli.take(a, &mut it)? || ropts.take(a, &mut it)? {
            continue;
        }
        match a.as_str() {
            "--policy" => policy_file = Some(it.next().ok_or("--policy 后面缺少文件路径")?.clone()),
            "--boss-policy" => boss_policy_file = Some(it.next().ok_or("--boss-policy 后面缺少文件路径")?.clone()),
            "--json" => as_json = true,
            "--total-ms" => total_ms = Some(parse_num(a, it.next())?),
            "--main-share" => main_share = parse_num(a, it.next())?,
            "--grace-ms" => grace_ms = Some(parse_num(a, it.next())?),
            s if s.starts_with('-') => return Err(format!("solve 不认识的参数: {s}")),
            s if input.is_none() => input = Some(s.to_owned()),
            s => return Err(format!("多余的参数: {s}")),
        }
    }
    let input = input.ok_or("solve 需要场景或根状态文件路径")?;
    ropts.finish()?;
    let (mut policy, _) = policy::resolve(SearchPolicy::default(), policy_file.as_deref(), &cli)?;
    let boss = match &boss_policy_file {
        Some(f) => Some(policy::resolve(SearchPolicy::default(), Some(f), &cli)?.0),
        None => None,
    };
    let (state, root_kind) = teacher::load_any_root(&input)?;
    let mut used_boss = false;
    if let Some(b) = &boss {
        let (p, u) = bench::pick_policy(&state, &policy, Some(b));
        policy = p.clone();
        used_boss = u;
    }
    if root_kind == "hostRequest" && teacher::host_request_is_non_final_act3_boss(&input)? {
        policy.is_non_final_act3_boss = true;
    }
    let budget = match total_ms {
        Some(t) => Some(refine::TimeBudget::new(t, main_share, grace_ms.unwrap_or_else(|| refine::TimeBudget::default_grace_ms(t)))?),
        None => None,
    };
    let solved = match &budget {
        Some(b) => refine::solve_budgeted_with(&state, &policy, &ropts, outcome::MetricKind::V2, b)?,
        None => refine::solve_with(&state, &policy, &ropts, outcome::MetricKind::V2)?,
    };
    if let Some(t) = &solved.timing {
        eprintln!("solve_wall_ms={} stopped_by={} hard_stopped={}", t.wall_ms, t.stopped_by, t.hard_stopped);
    }
    let mut resp = solved.resp.clone();
    resp.actions = solved.actions.clone();
    let fin = solved.final_outcome.clone();
    if as_json {
        // 上游响应原样输出（精修换过路线时 actions 为最终路线），另加 finalOutcome（进程内回放得到的
        // 终局结果，口径同 bench），精修时另加 refine 与 nodesExpandedTotal。
        let mut v = serde_json::to_value(&resp).map_err(|e| format!("序列化失败: {e}"))?;
        let fv = serde_json::to_value(&fin).map_err(|e| format!("序列化失败: {e}"))?;
        if let Some(obj) = v.as_object_mut() {
            obj.insert("finalOutcome".to_owned(), fv);
            if let Some(r) = &solved.refine {
                obj.insert("refine".to_owned(), serde_json::to_value(r).map_err(|e| format!("序列化失败: {e}"))?);
                obj.insert("nodesExpandedTotal".to_owned(), serde_json::json!(solved.nodes_total));
            }
            if let Some(t) = &solved.timing {
                obj.insert("timing".to_owned(), serde_json::to_value(t).map_err(|e| format!("序列化失败: {e}"))?);
                obj.insert("nodesExpandedTotal".to_owned(), serde_json::json!(solved.nodes_total));
            }
            obj.insert("rootKind".to_owned(), serde_json::json!(root_kind));
            obj.insert("bossPolicy".to_owned(), serde_json::json!(used_boss));
            obj.insert("isNonFinalAct3Boss".to_owned(), serde_json::json!(policy.is_non_final_act3_boss));
        }
        let text = serde_json::to_string_pretty(&v).map_err(|e| format!("序列化失败: {e}"))?;
        println!("{text}");
    } else {
        print_summary(&state, &resp, &fin);
        if let Some(r) = &solved.refine {
            println!(
                "逐回合重解: 做了 {} 次，额外展开 {} 节点（合计 {}）",
                r.solves, r.nodes_extra, solved.nodes_total
            );
            if let (Some(rounds), Some(crit)) = (r.rounds, r.critical_path_nodes) {
                println!("  并行：{rounds} 轮，关键路径节点 {crit}");
            }
            for st in &r.steps {
                println!(
                    "  {}第 {} 回合开头（前缀 {} 步）: 候选 v2 {}{}  节点 {}{}",
                    st.round.map_or(String::new(), |x| format!("[第 {x} 轮{}] ", st.kind.as_deref().map_or("", |_| " 开局候选"))),
                    st.turn.unwrap_or(st.step) + 1,
                    st.prefix_len,
                    st.candidate_centi.map_or("-".to_owned(), outcome::fmt_centi),
                    if st.candidate_won { "" } else { "（负）" },
                    st.nodes_expanded,
                    if st.adopted { "  ← 采用" } else { "" }
                );
            }
        }
    }
    Ok(())
}

const EVALUATE_USAGE: &str = "\
用法:
  sts2 evaluate <scenario.json|root.json> --actions <文件> [--name 根名] [--policy <策略.json>]

  在进程内从根状态回放一条动作序列，输出终局字段（finalHp、v1 与 v2 口径、求解器视角）的 JSON。
  --actions 可以是 PlannedAction 数组，也可以是 bench 结果 / 参照表（按 --name 找根，取 best.actions
  或 actions；--name 默认取根文件名）。--policy 只影响 v2 的药水计价（阈值覆盖、首领策略等）。
";

fn cmd_evaluate(args: &[String]) -> Result<(), String> {
    let mut input = None;
    let mut actions_path = None;
    let mut name = None;
    let mut policy_file = None;
    let mut it = args.iter();
    while let Some(a) = it.next() {
        match a.as_str() {
            "-h" | "--help" => {
                print!("{EVALUATE_USAGE}");
                return Ok(());
            }
            "--actions" => actions_path = Some(it.next().ok_or("--actions 后面缺少文件路径")?.clone()),
            "--name" => name = Some(it.next().ok_or("--name 后面缺少根名")?.clone()),
            "--policy" => policy_file = Some(it.next().ok_or("--policy 后面缺少文件路径")?.clone()),
            s if s.starts_with('-') => return Err(format!("evaluate 不认识的参数: {s}\n\n{EVALUATE_USAGE}")),
            s if input.is_none() => input = Some(s.to_owned()),
            s => return Err(format!("多余的参数: {s}")),
        }
    }
    let input = input.ok_or_else(|| format!("evaluate 需要根状态文件\n\n{EVALUATE_USAGE}"))?;
    let actions_path = actions_path.ok_or_else(|| format!("evaluate 需要 --actions\n\n{EVALUATE_USAGE}"))?;
    let name = name.unwrap_or_else(|| {
        std::path::Path::new(&input).file_stem().map(|s| s.to_string_lossy().into_owned()).unwrap_or_default()
    });
    let (policy, _) =
        policy::resolve(bench::bench_base_policy(), policy_file.as_deref(), &policy::CliOverrides::default())?;
    let state = load_root(&input)?;
    let actions = load_actions(&actions_path, &name)?;
    // 不知道搜索声称什么：按回放自身核对（胜负取回放、hpLost 取回放）。
    let mut probe = state.clone();
    let mut won = false;
    for a in &actions {
        match outcome::apply(&mut probe, a) {
            Ok(sts2_kernel::StepOutcome::CombatEnded { won: w }) => {
                won = w;
                break;
            }
            Ok(_) => {}
            Err(_) => break,
        }
    }
    let lost = probe.player.cumulative_hp_lost - state.player.cumulative_hp_lost;
    let fin = outcome::evaluate(&state, &actions, won, lost, &policy);
    let text = serde_json::to_string_pretty(&fin).map_err(|e| format!("序列化失败: {e}"))?;
    println!("{text}");
    Ok(())
}

/// 读一条动作序列：PlannedAction 数组，或 bench 结果 / 参照表里名为 `name` 的根。
pub fn load_actions(path: &str, name: &str) -> Result<Vec<PlannedAction>, String> {
    let v: serde_json::Value =
        serde_json::from_slice(&read_file(path)?).map_err(|e| format!("{path}: JSON 解析失败: {e}"))?;
    if v.is_array() {
        return serde_json::from_value(v).map_err(|e| format!("{path}: 动作序列解析失败: {e}"));
    }
    let roots = v.get("roots").and_then(|r| r.as_array()).ok_or_else(|| format!("{path}: 没有 roots 数组"))?;
    let r = roots
        .iter()
        .find(|r| r.get("name").and_then(|n| n.as_str()) == Some(name))
        .ok_or_else(|| format!("{path}: 找不到根 {name}"))?;
    let actions = r
        .get("best")
        .and_then(|b| b.get("actions"))
        .or_else(|| r.get("actions"))
        .ok_or_else(|| format!("{path}: 根 {name} 没有动作序列"))?;
    serde_json::from_value(actions.clone()).map_err(|e| format!("{path}: 根 {name} 的动作序列解析失败: {e}"))
}

fn cmd_step(args: &[String]) -> Result<(), String> {
    let [path] = args else {
        return Err("step 需要且只需要一个请求文件路径".to_owned());
    };
    let resp = sts2_combat_rs::step_oracle_json(&read_file(path)?);
    let text = serde_json::to_string_pretty(&resp).map_err(|e| format!("序列化失败: {e}"))?;
    println!("{text}");
    if resp.outcome == "Error" || resp.outcome == "Unsupported" {
        return Err(format!(
            "step 返回 {}: {}",
            resp.error_code.as_deref().unwrap_or("?"),
            resp.error.as_deref().unwrap_or("")
        ));
    }
    Ok(())
}

fn read_file(path: &str) -> Result<Vec<u8>, String> {
    std::fs::read(path).map_err(|e| format!("读取 {path}: {e}"))
}

fn parse_num<T: std::str::FromStr>(flag: &str, v: Option<&String>) -> Result<T, String> {
    let v = v.ok_or_else(|| format!("{flag} 后面缺少数值"))?;
    v.parse().map_err(|_| format!("{flag} 的值不是合法数字: {v}"))
}

/// 场景文件现场建局；根状态文件走 `import_live_state`。
fn load_root(path: &str) -> Result<BattleState, String> {
    let value: serde_json::Value = serde_json::from_slice(&read_file(path)?)
        .map_err(|e| format!("{path}: JSON 解析失败: {e}"))?;
    let is_scenario = value.get("deck").is_some() && value.get("enemies").is_some();
    if is_scenario {
        let sc: scenario::Scenario =
            serde_json::from_value(value).map_err(|e| format!("{path}: 场景解析失败: {e}"))?;
        scenario::build(&sc)
    } else {
        let live: LiveStateJson =
            serde_json::from_value(value).map_err(|e| format!("{path}: 根状态解析失败: {e}"))?;
        import_live_state(&live, &Sts2Content).map_err(|e| format!("{path}: 导入根状态失败: {e}"))
    }
}

fn print_summary(root: &BattleState, resp: &InCombatSolveResponse, fin: &outcome::FinalOutcome) {
    let s = &resp.stats;
    let per_sec = if s.elapsed_ms > 0 {
        s.transition_count as f64 * 1000.0 / s.elapsed_ms as f64
    } else {
        0.0
    };
    println!("结果:     {}", if s.won { "胜利" } else { "未取胜" });
    println!("掉血:     {}", s.hp_lost);
    println!(
        "终局:     生命 {}  用药 {}（开战持有 {}）  折算终局生命 {}（每瓶折 {} 点）",
        fin.final_hp,
        fin.potions_used,
        fin.potions_held_at_start,
        fin.adjusted_final_hp,
        outcome::POTION_HP_COST
    );
    if let Some(m) = &fin.metric_v2 {
        println!(
            "v2 口径:  折算 {}（字面 {}）  药水栏价值 开战 {} → 终局 {}，开战持有的用掉 {} 瓶（价值 {}）",
            outcome::fmt_centi(m.adjusted_centi),
            outcome::fmt_centi(m.literal_centi),
            m.potion_value_start,
            m.potion_value_end,
            m.root_potions_consumed,
            m.root_value_consumed
        );
        println!(
            "求解器视角: 长期生命差 {}  药水机会成本 {}  V = {}",
            outcome::fmt_centi(m.solver_persistent_centi),
            outcome::fmt_centi(m.solver_potion_cost_centi),
            outcome::fmt_centi(m.solver_objective_centi)
        );
    }
    if !fin.replay.ok {
        println!("!!! 进程内回放未通过: {}", fin.replay.issues.join("; "));
    }
    println!("展开节点: {}", resp.nodes_expanded);
    println!("转移数:   {}", s.transition_count);
    println!("耗时:     {} ms（{per_sec:.0} 转移/秒）", s.elapsed_ms);
    println!("终止原因: {}", s.termination);
    println!("动作 {} 条:", resp.actions.len());
    for (i, a) in resp.actions.iter().enumerate() {
        println!("  {:>3}. {}", i + 1, describe_action(root, a));
    }
}

fn describe_action(root: &BattleState, a: &PlannedAction) -> String {
    let (text, choices) = match a {
        PlannedAction::TurnSetup { choices } => ("回合开始选择".to_owned(), choices),
        PlannedAction::PlayCard { card_handle, target_handle, choices } => {
            let card = u32::try_from(*card_handle)
                .ok()
                .and_then(|h| root.card(CardHandle(h)))
                .map(|c| {
                    let plus = if c.upgrade_level > 0 { "+" } else { "" };
                    format!("{:?}{plus}", c.id)
                })
                .unwrap_or_else(|| format!("牌#{card_handle}"));
            (format!("出牌 {card}{}", target_text(root, *target_handle)), choices)
        }
        PlannedAction::UsePotion { potion_slot, potion_id, target_handle, choices } => (
            format!("药水 {potion_id:?}（栏位 {potion_slot}）{}", target_text(root, *target_handle)),
            choices,
        ),
        PlannedAction::EndTurn { choices } => ("结束回合".to_owned(), choices),
    };
    match choices {
        Some(c) if !c.is_empty() => format!("{text}  选择 {c:?}"),
        _ => text,
    }
}

fn target_text(root: &BattleState, target: Option<i32>) -> String {
    let Some(h) = target else { return String::new() };
    let name = root
        .creatures
        .iter()
        .find(|c| c.handle.0 as i32 == h)
        .map(|c| match c.monster_id {
            Some(m) => format!("{m:?}#{h}"),
            None => format!("玩家#{h}"),
        })
        .unwrap_or_else(|| format!("#{h}"));
    format!(" → {name}")
}
