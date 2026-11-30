mod audit;
mod bench;
mod canonical;
mod compare;
mod diff_state;
mod outcome;
mod policy;
mod scenario;
mod solve_host;
mod step_host;
mod teacher;

use std::process::ExitCode;
use sts2_content::Sts2Content;
use sts2_kernel::snapshot::{LiveStateJson, export_live_state, import_live_state};
use sts2_kernel::{BattleState, CardHandle};
use sts2_search::{InCombatSolveResponse, PlannedAction, SearchEngine, SearchPolicy};
use sts2_types::{CardId, MonsterId, PotionId, PowerId, RelicId};

const USAGE: &str = "\
用法:
  sts2 info
  sts2 new <scenario.json> [-o <root.json>]
  sts2 solve <scenario.json|root.json> [--policy <策略.json>] [--beam N] [--nodes N] [--dop N] [--time-ms N] [--json]
  sts2 step <request.json>
  sts2 step-host <request.json>
  sts2 bench <路径...> [--policy <策略.json>] [--beam N] [--nodes N] [--dop N] [--time-ms N] [-o <results.json>]
  sts2 compare <base.json> <cand.json> [--exact]
  sts2 diff-state <a.json> <b.json> [--ignore <模式>]... [--ignore-file <文件>] [--max N] [--by-section] [--json] [--canonical]
  sts2 audit-divergence <scenario.json|root.json> --reference <参照.json> [--name 根名] [--policy <策略.json>] [--tolerance N] [--no-refine] [--json-out <结果.json>]

  new      按场景建局，导出开战后的根状态（LiveStateJson）
  solve    求解；输入顶层同时有 deck 和 enemies 键视为场景，否则视为根状态
           --policy 是对 SearchPolicy::default() 的部分覆盖（JSON 对象，不认识的键报错），
           命令行显式给的 --beam/--nodes/--dop/--time-ms 再覆盖文件里的值
  step     请求为 {\"state\": <LiveStateJson>, \"actions\": [...]}，输出响应 JSON
  step-host  同 step，请求可另带 actIndex/mapCol/mapRow 写进静态上下文；响应另带 hostContext 与 derived.costs（各牌实际费用）
  bench    批跑一组场景/根状态；--time-ms 默认 0 = 不限时（sts2 bench --help）
  compare  对比两份 bench 结果（sts2 compare --help）
  diff-state  按字段路径比较两份状态或 step 响应；退出码 0 相同、1 有差异、2 出错（sts2 diff-state --help）
  audit-divergence  关键分歧步审计：沿参照路线逐前缀交给被审策略续解，找它在哪一步走偏（sts2 audit-divergence --help）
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
        Some("teacher-convert") => teacher::run(&args[1..]),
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
    scenario::ensure_exportable(&state)?;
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
    let mut as_json = false;
    let mut it = args.iter();
    while let Some(a) = it.next() {
        if cli.take(a, &mut it)? {
            continue;
        }
        match a.as_str() {
            "--policy" => policy_file = Some(it.next().ok_or("--policy 后面缺少文件路径")?.clone()),
            "--json" => as_json = true,
            s if s.starts_with('-') => return Err(format!("solve 不认识的参数: {s}")),
            s if input.is_none() => input = Some(s.to_owned()),
            s => return Err(format!("多余的参数: {s}")),
        }
    }
    let input = input.ok_or("solve 需要场景或根状态文件路径")?;
    let (policy, _) = policy::resolve(SearchPolicy::default(), policy_file.as_deref(), &cli)?;
    let state = load_root(&input)?;
    let resp = SearchEngine
        .solve_state(&state, &policy, &Sts2Content)
        .map_err(|e| format!("求解失败: {e}"))?;
    let fin = outcome::evaluate(&state, &resp.actions, resp.stats.won, resp.stats.hp_lost);
    if as_json {
        // 上游响应原样输出，另加 finalOutcome（进程内回放得到的终局结果，口径同 bench）。
        let mut v = serde_json::to_value(&resp).map_err(|e| format!("序列化失败: {e}"))?;
        let fv = serde_json::to_value(&fin).map_err(|e| format!("序列化失败: {e}"))?;
        if let Some(obj) = v.as_object_mut() {
            obj.insert("finalOutcome".to_owned(), fv);
        }
        let text = serde_json::to_string_pretty(&v).map_err(|e| format!("序列化失败: {e}"))?;
        println!("{text}");
    } else {
        print_summary(&state, &resp, &fin);
    }
    Ok(())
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
