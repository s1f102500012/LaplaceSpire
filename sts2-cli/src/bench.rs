//! `sts2 bench`：对一批场景/根状态逐个求解，打表并可写出结果 JSON，供 `compare` 对比。

use serde::{Deserialize, Serialize};
use std::path::{Path, PathBuf};
use sts2_search::SearchPolicy;

use crate::outcome::FinalOutcome;

pub const USAGE: &str = "\
用法:
  sts2 bench <路径...> [--policy <策略.json>] [--boss-policy <策略.json>] [--beam N] [--nodes N] [--dop N]
             [--time-ms N] [--refine-turns N [--refine-mode serial|parallel] [--refine-lanes N] [--refine-lane-dop N]
             [--refine-openings K]] [--jobs N] [--escort-ref <参照.json> [--escort-stages all|mid|boundary]] [-o <results.json>]

  路径可以是目录（取其中所有 *.json，按文件名排序，不递归）或单个文件，可给多个。
  每个文件按 solve 的规则识别为场景或根状态。

  --policy F    策略文件：对基准策略（SearchPolicy::default()，但 timeBudgetMs = 0）的部分覆盖，
                JSON 对象，对象逐键递归合并、其它值整体替换，不认识的键报错。下面四个参数
                显式给出时覆盖文件里的值。结果 JSON 记录完整生效策略（policy）与 policyFile
  --beam N      束宽，默认 60
  --nodes N     最多展开节点数，默认 120000
  --dop N       并行度，默认 1。不限时下结果只取决于输入，与并行度和线程调度无关：任意并行度
                逐字相同、可复现，验收与建参照可以用任意并行度（docs/search/dop-determinism.md）
  --time-ms N   时间预算（毫秒），默认 0 = 不限时，只靠 --nodes 截断。
                非 0 时按墙钟截断，结果会随机器负载变化，不可复现
  --boss-policy F  首领房（根状态的房间类型为 Boss）改用这份策略文件（同样叠加命令行参数）；
                上游生产配置首领房只差 maxTurns 40
  --refine-turns N  逐回合重解精修：沿当前最好路线依次在第 2…N+1 回合开头定住前缀、用同一策略重解，
                按 v2 口径严格更好才换路线（sts2-cli/src/refine.rs）。默认 0 = 不精修。
                结果里 refine.steps[i].bestAfter 就是 N = i+1 的结果；nodesExpanded 等含额外展开
  --refine-mode M  serial（默认，即上面的串行语义）或 parallel（分轮并行重解：第 1 轮从主路线第 1…N 回合末
                同时重解、取严格更好里最好的，采纳了从第 t* 回合末出发的就从新路线第 t*+1…N 回合末再来一轮）。
                并行版结果里 steps 另有 round / turn，refine 另有 rounds / criticalPathNodes / lanes / laneDop
  --refine-lanes N  并行版同时跑的路数，默认 4，上限 4；与 --jobs 相乘就是同时求解数，批跑时不要超过 6
  --refine-lane-dop N  并行版每路并行度，默认 1（不限时下任意每路并行度结果都相同、逐字可复现）
  --refine-openings K  并行版多开局候选个数，默认 1（第 1 轮另从 K 个不同的第 1 回合末局面出发；0 = 只沿主路线）
  --jobs N      同时求解的根数（每根仍按 --dop 求解，结果与 --jobs 1 相同），默认 1
  --escort-ref F  诊断「参照保送」（实验 A，docs/search/speed-ceiling-experiments.md）：F 是 bench 结果或
                参照表，按根名取参照路线；搜索中参照路线上的局面在每次束截断时都保证留下（sts2_search::escort）。
                结果里每根另带 escort 统计。只在并行度 1、不精修时有意义
  --escort-stages S  保送生效的截断：all（默认）/ mid（只回合内）/ boundary（只回合边界：短名单、最终截断、开局待选项）
  -o PATH       写出结果 JSON

  每根求解后在进程内从同一个根状态回放动作序列，记录终局字段：v1 的 finalHp / potionsUsed /
  potionsHeldAtStart / adjustedFinalHp，以及 metricV2（v2 口径 adjustedCenti、字面口径 literalCenti、
  药水栏价值、求解器视角），口径见 sts2-cli/src/outcome.rs，与 tools/reference.py 相同。
  表里的「折算」带 ! 表示回放与搜索声称不一致；「掉血」带 ! 表示报告的掉血或胜负与回放不一致（replay.matchesSearch 为假）。
";

/// 结果文件格式版本。
pub const FORMAT_VERSION: u32 = 1;

#[derive(Clone, Debug, PartialEq, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct SearchParams {
    pub beam_width: usize,
    pub max_nodes: usize,
    pub dop: usize,
    pub time_budget_ms: u64,
}

#[derive(Clone, Debug, PartialEq, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct RootOutcome {
    pub won: bool,
    pub hp_lost: i32,
    /// 根状态里玩家的当前生命 / 最大生命（开战时）。
    pub start_hp: i32,
    pub start_max_hp: i32,
    pub nodes_expanded: usize,
    pub transition_count: u64,
    pub elapsed_ms: u64,
    pub termination: String,
    pub score: i64,
    /// 原样存 `InCombatSolveResponse.actions`；对比时按 JSON 值逐条比较。
    pub actions: Vec<serde_json::Value>,
    /// 进程内回放得到的终局结果（finalHp、potionsUsed、potionsHeldAtStart、adjustedFinalHp……），
    /// 平铺在同一层。旧格式结果没有这些字段，读进来是 `None`。
    #[serde(flatten)]
    pub final_outcome: Option<FinalOutcome>,
    /// 用了 --boss-policy 的根。
    #[serde(default, skip_serializing_if = "std::ops::Not::not")]
    pub boss_policy: bool,
    /// 逐回合重解精修的记录（--refine-turns > 0）。
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub refine: Option<crate::refine::RefineInfo>,
    /// 主求解在根状态上做的闭包证明（`sts2_search::pruning::ClosureCertificate`）：
    /// 战斗中不可能回血 / 不可能加最大生命。旧格式结果没有，读进来是 `None`。
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub closure_healing_certified: Option<bool>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub closure_growth_zero_certified: Option<bool>,
    /// 参照保送的统计（--escort-ref）。
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub escort: Option<serde_json::Value>,
}


#[derive(Clone, Debug, PartialEq, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct RootRecord {
    pub name: String,
    pub path: String,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub error: Option<String>,
    #[serde(flatten)]
    pub outcome: Option<RootOutcome>,
}

#[derive(Clone, Debug, Default, PartialEq, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct Summary {
    pub roots: usize,
    pub won: usize,
    pub lost: usize,
    pub errors: usize,
    pub hp_lost_total: i64,
    pub nodes_total: u64,
    pub elapsed_ms_total: u64,
    /// 各根折算终局生命之和；有根缺终局字段（旧格式）时不写。
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub adjusted_final_hp_total: Option<i64>,
    /// 进程内回放未通过（与搜索声称不一致或走不通）的根数；旧格式不写。
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub replay_issues: Option<usize>,
    /// 各根 v2 折算终局生命之和（centi）；有根缺 v2 字段时不写。
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub adjusted_final_hp_v2_total_centi: Option<i64>,
}

#[derive(Clone, Debug, PartialEq, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct ParallelRefineParams {
    pub lanes: usize,
    pub lane_dop: usize,
    pub openings: usize,
}

#[derive(Clone, Debug, PartialEq, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct BenchResults {
    pub format_version: u32,
    pub search: SearchParams,
    pub roots: Vec<RootRecord>,
    pub summary: Summary,
    /// 完整生效策略（`SearchPolicy` 的 JSON）。旧版 bench 结果没有。
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub policy: Option<serde_json::Value>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub policy_file: Option<String>,
    /// 首领房用的完整生效策略与策略文件（--boss-policy）。
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub boss_policy: Option<serde_json::Value>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub boss_policy_file: Option<String>,
    /// 逐回合重解回合数（0 不写）。
    #[serde(default, skip_serializing_if = "is_zero")]
    pub refine_turns: usize,
    /// 并行重解的参数（`--refine-mode parallel` 时写；串行不写）。
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub refine_parallel: Option<ParallelRefineParams>,
    /// 结果里终局字段的口径版本（v2 起写；没有这个键的是 v1 结果）。
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub metric_version: Option<u32>,
}

fn is_zero(n: &usize) -> bool {
    *n == 0
}

impl Summary {
    pub fn from_records(records: &[RootRecord]) -> Self {
        let mut s = Summary { roots: records.len(), ..Default::default() };
        let mut adj = Some(0i64);
        let mut v2 = Some(0i64);
        let mut issues = Some(0usize);
        for r in records {
            if let Some(o) = &r.outcome {
                match &o.final_outcome {
                    Some(f) => {
                        adj = adj.map(|t| t + i64::from(f.adjusted_final_hp));
                        v2 = match (v2, &f.metric_v2) {
                            (Some(t), Some(m)) => Some(t + m.adjusted_centi),
                            _ => None,
                        };
                        issues = issues.map(|n| n + usize::from(!f.replay.ok));
                    }
                    None => {
                        adj = None;
                        v2 = None;
                        issues = None;
                    }
                }
            }
            match &r.outcome {
                Some(o) => {
                    if o.won {
                        s.won += 1;
                    } else {
                        s.lost += 1;
                    }
                    s.hp_lost_total += i64::from(o.hp_lost);
                    s.nodes_total += o.nodes_expanded as u64;
                    s.elapsed_ms_total += o.elapsed_ms;
                }
                None => s.errors += 1,
            }
        }
        s.adjusted_final_hp_total = adj;
        s.adjusted_final_hp_v2_total_centi = v2;
        s.replay_issues = issues;
        s
    }
}

pub fn run(args: &[String]) -> Result<(), String> {
    let mut inputs = Vec::new();
    let mut output = None;
    let mut cli = crate::policy::CliOverrides::default();
    let mut policy_file = None;
    let mut boss_policy_file = None;
    let mut ropts = crate::refine::RefineOpts::default();
    let mut jobs = 1usize;
    let mut escort_ref: Option<String> = None;
    let mut escort_stages = sts2_search::escort::STAGE_MID | sts2_search::escort::STAGE_BOUNDARY;
    let mut it = args.iter();
    while let Some(a) = it.next() {
        if cli.take(a, &mut it)? || ropts.take(a, &mut it)? {
            continue;
        }
        match a.as_str() {
            "-h" | "--help" => {
                print!("{USAGE}");
                return Ok(());
            }
            "--policy" => policy_file = Some(it.next().ok_or("--policy 后面缺少文件路径")?.clone()),
            "--boss-policy" => boss_policy_file = Some(it.next().ok_or("--boss-policy 后面缺少文件路径")?.clone()),
            "--jobs" => jobs = crate::parse_num::<usize>(a, it.next())?.max(1),
            "--escort-ref" => escort_ref = Some(it.next().ok_or("--escort-ref 后面缺少文件路径")?.clone()),
            "--escort-stages" => {
                escort_stages = match it.next().map(String::as_str) {
                    Some("all") => sts2_search::escort::STAGE_MID | sts2_search::escort::STAGE_BOUNDARY,
                    Some("mid") => sts2_search::escort::STAGE_MID,
                    Some("boundary") => sts2_search::escort::STAGE_BOUNDARY,
                    other => return Err(format!("--escort-stages 取 all / mid / boundary，给的是 {other:?}")),
                }
            }
            "-o" | "--output" => output = Some(it.next().ok_or("-o 后面缺少文件路径")?.clone()),
            s if s.starts_with('-') => return Err(format!("bench 不认识的参数: {s}\n\n{USAGE}")),
            s => inputs.push(s.to_owned()),
        }
    }
    ropts.finish()?;
    let refine_turns = ropts.turns;
    let (policy, policy_value) = crate::policy::resolve(bench_base_policy(), policy_file.as_deref(), &cli)?;
    let boss = match &boss_policy_file {
        Some(f) => Some(crate::policy::resolve(bench_base_policy(), Some(f), &cli)?),
        None => None,
    };
    if inputs.is_empty() {
        return Err(format!("bench 需要至少一个路径\n\n{USAGE}"));
    }
    let files = collect_files(&inputs)?;
    if files.is_empty() {
        return Err("给出的路径里没有 .json 文件".to_owned());
    }
    let names: Vec<String> = files.iter().map(|p| root_name(p)).collect();
    check_unique_names(&names, &files)?;

    let params = SearchParams {
        beam_width: policy.beam_width,
        max_nodes: policy.max_nodes,
        dop: policy.max_degree_of_parallelism,
        time_budget_ms: policy.time_budget_ms,
    };
    if let Some(f) = &policy_file {
        let diffs = crate::policy::result_diffs(&serde_json::to_value(bench_base_policy()).unwrap_or_default(), &policy_value);
        println!("策略文件 {f}（相对默认策略: {}）", if diffs.is_empty() { "无变化".to_owned() } else { diffs.join("；") });
    }
    if let (Some(f), Some((_, bv))) = (&boss_policy_file, &boss) {
        let diffs = crate::policy::result_diffs(&policy_value, bv);
        println!("首领房策略 {f}（相对上面的策略: {}）", if diffs.is_empty() { "无变化".to_owned() } else { diffs.join("；") });
    }
    println!(
        "束宽 {}  节点上限 {}  并行度 {}  时间预算 {}  逐回合重解 {}  同时求解 {} 根",
        params.beam_width,
        params.max_nodes,
        params.dop,
        if params.time_budget_ms == 0 { "不限".to_owned() } else { format!("{} ms", params.time_budget_ms) },
        if ropts.mode == crate::refine::RefineMode::Parallel && refine_turns > 0 {
            format!("{refine_turns}（并行 {} 路 × 每路并行度 {}，开局候选 {}）", ropts.lanes, ropts.lane_dop, ropts.openings)
        } else {
            refine_turns.to_string()
        },
        jobs
    );
    let name_w = names.iter().map(|n| display_width(n)).max().unwrap_or(0).max(display_width("名字"));
    print_row(name_w, ["名字", "结果", "掉血", "终局", "用药", "折算", "v2", "展开节点", "转移数", "耗时ms"].map(str::to_owned));

    let boss_pol = boss.as_ref().map(|(p, _)| p);
    let print_lock = std::sync::Mutex::new(());
    let solve_rec = |path: &PathBuf, name: &String| -> RootRecord {
        let path_text = path.display().to_string();
        let res = solve_one(&path_text, &policy, boss_pol, &ropts, escort_ref.as_deref().map(|f| (f, name.as_str(), escort_stages)));
        let _g = print_lock.lock().unwrap_or_else(|e| e.into_inner());
        match res {
            Ok(o) => {
                let f = o.final_outcome.as_ref();
                print_row(
                    name_w,
                    [
                        name.clone(),
                        if o.won { "胜".to_owned() } else { "负".to_owned() },
                        format!("{}{}", o.hp_lost, if f.is_some_and(|f| !f.replay.matches_search) { "!" } else { "" }),
                        f.map_or("-".to_owned(), |f| f.final_hp.to_string()),
                        f.map_or("-".to_owned(), |f| f.potions_used.to_string()),
                        f.map_or("-".to_owned(), |f| format!("{}{}", f.adjusted_final_hp, if f.replay.ok { "" } else { "!" })),
                        f.and_then(|f| f.metric_v2.as_ref()).map_or("-".to_owned(), |m| crate::outcome::fmt_centi(m.adjusted_centi)),
                        o.nodes_expanded.to_string(),
                        o.transition_count.to_string(),
                        o.elapsed_ms.to_string(),
                    ],
                );
                RootRecord { name: name.clone(), path: path_text, error: None, outcome: Some(o) }
            }
            Err(e) => {
                println!("{}  错误: {e}", pad(name, name_w));
                RootRecord { name: name.clone(), path: path_text, error: Some(e), outcome: None }
            }
        }
    };
    let records = run_parallel(&files, &names, jobs, solve_rec);

    let summary = Summary::from_records(&records);
    println!(
        "合计: {} 根（胜 {}，负 {}，错误 {}）  掉血合计 {}  折算终局生命合计 v1 {} / v2 {}  节点合计 {}  总耗时 {} ms",
        summary.roots,
        summary.won,
        summary.lost,
        summary.errors,
        summary.hp_lost_total,
        summary.adjusted_final_hp_total.map_or("-".to_owned(), |t| t.to_string()),
        summary.adjusted_final_hp_v2_total_centi.map_or("-".to_owned(), crate::outcome::fmt_centi),
        summary.nodes_total,
        summary.elapsed_ms_total
    );
    for r in &records {
        if let Some(f) = r.outcome.as_ref().and_then(|o| o.final_outcome.as_ref()) {
            if !f.replay.ok {
                eprintln!("警告: {} 进程内回放未通过: {}", r.name, f.replay.issues.join("; "));
            }
        }
    }
    let time_limited = records
        .iter()
        .filter(|r| r.outcome.as_ref().is_some_and(|o| o.termination == "TimeLimit"))
        .count();
    if time_limited > 0 {
        eprintln!("警告: {time_limited} 根因时间预算截断（TimeLimit），结果不可复现");
    }

    let errors = summary.errors;
    let results = BenchResults {
        format_version: FORMAT_VERSION,
        search: params,
        roots: records,
        summary,
        policy: Some(policy_value),
        policy_file,
        boss_policy: boss.map(|(_, v)| v),
        boss_policy_file,
        refine_turns,
        refine_parallel: (ropts.mode == crate::refine::RefineMode::Parallel && refine_turns > 0).then(|| ParallelRefineParams {
            lanes: ropts.lanes,
            lane_dop: ropts.lane_dop,
            openings: ropts.openings,
        }),
        metric_version: Some(crate::outcome::METRIC_VERSION),
    };
    if let Some(path) = output {
        let text = serde_json::to_string_pretty(&results).map_err(|e| format!("序列化失败: {e}"))?;
        std::fs::write(&path, text + "\n").map_err(|e| format!("写入 {path}: {e}"))?;
        println!("结果已写入 {path}");
    }
    if errors > 0 {
        return Err(format!("{errors} 根读取或求解失败"));
    }
    Ok(())
}

/// bench 的基准策略：默认值，但不限时。
pub fn bench_base_policy() -> SearchPolicy {
    SearchPolicy { time_budget_ms: 0, ..SearchPolicy::default() }
}

/// 按 --jobs 并发求解，结果按输入顺序返回。
fn run_parallel<F>(files: &[PathBuf], names: &[String], jobs: usize, f: F) -> Vec<RootRecord>
where
    F: Fn(&PathBuf, &String) -> RootRecord + Sync,
{
    if jobs <= 1 {
        return files.iter().zip(names).map(|(p, n)| f(p, n)).collect();
    }
    let next = std::sync::atomic::AtomicUsize::new(0);
    let slots: Vec<std::sync::Mutex<Option<RootRecord>>> = files.iter().map(|_| std::sync::Mutex::new(None)).collect();
    std::thread::scope(|sc| {
        for _ in 0..jobs.min(files.len()) {
            sc.spawn(|| loop {
                let i = next.fetch_add(1, std::sync::atomic::Ordering::Relaxed);
                if i >= files.len() {
                    break;
                }
                let r = f(&files[i], &names[i]);
                *slots[i].lock().unwrap_or_else(|e| e.into_inner()) = Some(r);
            });
        }
    });
    slots
        .into_iter()
        .map(|m| m.into_inner().unwrap_or_else(|e| e.into_inner()).expect("每根都有结果"))
        .collect()
}

/// 首领房且给了首领策略时用它。
pub fn pick_policy<'a>(state: &sts2_kernel::BattleState, policy: &'a SearchPolicy, boss: Option<&'a SearchPolicy>) -> (&'a SearchPolicy, bool) {
    match boss {
        Some(b) if state.static_ctx.room_type == sts2_types::RoomType::Boss => (b, true),
        _ => (policy, false),
    }
}

fn solve_one(
    path: &str,
    policy: &SearchPolicy,
    boss: Option<&SearchPolicy>,
    ropts: &crate::refine::RefineOpts,
    escort_ref: Option<(&str, &str, u8)>,
) -> Result<RootOutcome, String> {
    let state = crate::load_root(path)?;
    let (pol, used_boss) = pick_policy(&state, policy, boss);
    if let Some((file, name, stages)) = escort_ref {
        let acts = crate::load_actions(file, name)?;
        let exact: Vec<_> = crate::trace_ref::reference_points(&state, &acts)?.into_iter().map(|(h, p)| (h, p.k)).collect();
        let of: Vec<_> =
            crate::trace_ref::reference_points_order_free(&state, &acts)?.into_iter().map(|(h, p)| (h, p.k)).collect();
        sts2_search::escort::install_stages(&exact, &of, acts.len() as u32, stages);
    }
    let solved = crate::refine::solve_with(&state, pol, ropts, crate::outcome::MetricKind::V2);
    let escort = if escort_ref.is_some() {
        sts2_search::escort::take().and_then(|s| serde_json::to_value(s).ok())
    } else {
        None
    };
    let mut solved = solved?;
    // 报告的掉血再与回放核对：最终路线的声称值，以及最终路线就是主求解路线时搜索统计里的原值
    crate::outcome::check_reported_hp_lost(&mut solved.final_outcome, solved.claimed_won, solved.claimed_hp_lost);
    if solved.actions == solved.resp.actions && solved.resp.stats.hp_lost != solved.claimed_hp_lost {
        crate::outcome::check_reported_hp_lost(&mut solved.final_outcome, solved.resp.stats.won, solved.resp.stats.hp_lost);
    }
    let actions = solved
        .actions
        .iter()
        .map(serde_json::to_value)
        .collect::<Result<Vec<_>, _>>()
        .map_err(|e| format!("动作序列化失败: {e}"))?;
    Ok(RootOutcome {
        won: solved.claimed_won,
        hp_lost: solved.claimed_hp_lost,
        start_hp: state.player.current_hp,
        start_max_hp: state.player.max_hp,
        nodes_expanded: solved.nodes_total,
        transition_count: solved.transition_count_total,
        elapsed_ms: solved.elapsed_ms_total,
        termination: solved.resp.stats.termination.clone(),
        score: solved.resp.score,
        actions,
        final_outcome: Some(solved.final_outcome),
        boss_policy: used_boss,
        closure_healing_certified: Some(solved.resp.stats.closure_healing_certified),
        closure_growth_zero_certified: Some(solved.resp.stats.closure_growth_zero_certified),
        refine: solved.refine,
        escort,
    })
}

/// 目录展开成其中的 *.json（按文件名排序，不递归）；文件原样保留。参数之间保持给出的顺序。
pub fn collect_files(inputs: &[String]) -> Result<Vec<PathBuf>, String> {
    let mut files = Vec::new();
    for input in inputs {
        let p = Path::new(input);
        // 读不到元数据的当作单个文件，留给求解时记成该根的错误，不中断整批。
        if p.is_dir() {
            let mut found = Vec::new();
            for entry in std::fs::read_dir(p).map_err(|e| format!("读取目录 {input}: {e}"))? {
                let entry = entry.map_err(|e| format!("读取目录 {input}: {e}"))?;
                let path = entry.path();
                if path.is_file() && path.extension().is_some_and(|x| x == "json") {
                    found.push(path);
                }
            }
            found.sort_by(|a, b| a.file_name().cmp(&b.file_name()));
            files.extend(found);
        } else {
            files.push(p.to_path_buf());
        }
    }
    Ok(files)
}

pub fn root_name(path: &Path) -> String {
    path.file_stem().map(|s| s.to_string_lossy().into_owned()).unwrap_or_else(|| path.display().to_string())
}

/// compare 按名字配对，同名会配错，所以批跑时就拒绝。
fn check_unique_names(names: &[String], files: &[PathBuf]) -> Result<(), String> {
    for (i, n) in names.iter().enumerate() {
        if let Some(j) = names[..i].iter().position(|m| m == n) {
            return Err(format!(
                "根名字重复: {n}（{} 与 {}）",
                files[j].display(),
                files[i].display()
            ));
        }
    }
    Ok(())
}

fn print_row(name_w: usize, cols: [String; 10]) {
    let [name, result, hp, fin, pot, adj, v2, nodes, trans, ms] = cols;
    println!(
        "{}  {}  {}  {}  {}  {}  {}  {}  {}  {}",
        pad(&name, name_w),
        pad(&result, 4),
        pad_left(&hp, 6),
        pad_left(&fin, 4),
        pad_left(&pot, 4),
        pad_left(&adj, 5),
        pad_left(&v2, 7),
        pad_left(&nodes, 10),
        pad_left(&trans, 12),
        pad_left(&ms, 8)
    );
}

fn pad_left(s: &str, w: usize) -> String {
    format!("{}{s}", " ".repeat(w.saturating_sub(display_width(s))))
}

/// 终端显示宽度：CJK 等宽字符按 2 计。
pub fn display_width(s: &str) -> usize {
    s.chars().map(|c| if is_wide(c) { 2 } else { 1 }).sum()
}

fn is_wide(c: char) -> bool {
    matches!(c as u32, 0x1100..=0x115F | 0x2E80..=0xA4CF | 0xAC00..=0xD7A3 | 0xF900..=0xFAFF | 0xFE30..=0xFE4F | 0xFF00..=0xFF60 | 0xFFE0..=0xFFE6)
}

pub fn pad(s: &str, w: usize) -> String {
    let n = display_width(s);
    format!("{s}{}", " ".repeat(w.saturating_sub(n)))
}

#[cfg(test)]
mod tests {
    use super::*;
    use sts2_content::Sts2Content;
    use sts2_search::SearchEngine;

    /// 生产配置（束宽组合 + 自适应分级，`tools/policy-lab/policies/prod*.json`）关掉全部加速开关、节点上限调小。
    fn prod_noacc_policy(state: &sts2_kernel::BattleState, max_nodes: usize, dop: usize) -> SearchPolicy {
        let boss = state.static_ctx.room_type == sts2_types::RoomType::Boss;
        let over = serde_json::json!({
            "useBeamWidthPortfolio": true, "beamWidth": 96, "maxNodes": max_nodes,
            "maxCardBranchesPerNode": 64, "allowRandomCards": true,
            "maxTurns": if boss { 40 } else { 28 }, "timeBudgetMs": 0,
            "accelerations": {
                "enablePor": false, "enableHandPotionDedup": false, "enableMultisetChoiceDedup": false,
                "enableEndTurnPrefixReuse": false, "enableForcedEndTurnCompression": false,
                "enableClosurePruning": false
            }
        });
        let mut p = crate::policy::apply_overrides(bench_base_policy(), &over).unwrap();
        p.max_degree_of_parallelism = dop;
        p
    }

    /// 并行度 1 / 2 / 4 / 16、重复几遍，节点数、转移数、动作序列、分数逐字相同
    /// （`docs/search/dop-determinism.md`）。这一根在这个配置下大量命中「规范化键相同、推演结果不同」的
    /// 探针缓存项；修复前并行度 4 的转移数与并行度 1 不同（1756646 对 1755950），并行度 16 重复运行也会变。
    #[test]
    fn search_result_identical_across_dop_and_repeats() {
        let root = "corpus/restored/roots/q001-q09-silent-knowledge-demon-boss.json";
        let path = format!("{}/../{root}", env!("CARGO_MANIFEST_DIR"));
        let state = crate::load_root(&path).unwrap();
        let solve = |dop| SearchEngine.solve_state(&state, &prod_noacc_policy(&state, 40_000, dop), &Sts2Content).unwrap();
        let r1 = solve(1);
        assert!(r1.stats.won);
        for (dop, reps) in [(1usize, 1usize), (2, 1), (4, 3), (16, 2)] {
            for rep in 0..reps {
                let r = solve(dop);
                let tag = format!("并行度 {dop} 第 {} 遍", rep + 1);
                assert_eq!(r.nodes_expanded, r1.nodes_expanded, "{tag}: 节点数");
                assert_eq!(r.stats.transition_count, r1.stats.transition_count, "{tag}: 转移数");
                assert_eq!(r.actions, r1.actions, "{tag}: 动作序列");
                assert_eq!(r.score, r1.score, "{tag}: 分数");
            }
        }
    }
}
