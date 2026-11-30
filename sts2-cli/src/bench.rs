//! `sts2 bench`：对一批场景/根状态逐个求解，打表并可写出结果 JSON，供 `compare` 对比。

use serde::{Deserialize, Serialize};
use std::path::{Path, PathBuf};
use sts2_content::Sts2Content;
use sts2_search::{SearchEngine, SearchPolicy};

pub const USAGE: &str = "\
用法:
  sts2 bench <路径...> [--beam N] [--nodes N] [--dop N] [--time-ms N] [-o <results.json>]

  路径可以是目录（取其中所有 *.json，按文件名排序，不递归）或单个文件，可给多个。
  每个文件按 solve 的规则识别为场景或根状态。

  --beam N      束宽，默认 60
  --nodes N     最多展开节点数，默认 120000
  --dop N       并行度，默认 1（不影响结果）
  --time-ms N   时间预算（毫秒），默认 0 = 不限时，只靠 --nodes 截断。
                非 0 时按墙钟截断，结果会随机器负载变化，不可复现
  -o PATH       写出结果 JSON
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
}

#[derive(Clone, Debug, PartialEq, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct BenchResults {
    pub format_version: u32,
    pub search: SearchParams,
    pub roots: Vec<RootRecord>,
    pub summary: Summary,
}

impl Summary {
    pub fn from_records(records: &[RootRecord]) -> Self {
        let mut s = Summary { roots: records.len(), ..Default::default() };
        for r in records {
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
        s
    }
}

pub fn run(args: &[String]) -> Result<(), String> {
    let mut inputs = Vec::new();
    let mut output = None;
    let mut policy = SearchPolicy { time_budget_ms: 0, ..SearchPolicy::default() };
    let mut it = args.iter();
    while let Some(a) = it.next() {
        match a.as_str() {
            "-h" | "--help" => {
                print!("{USAGE}");
                return Ok(());
            }
            "--beam" => policy.beam_width = crate::parse_num(a, it.next())?,
            "--nodes" => policy.max_nodes = crate::parse_num(a, it.next())?,
            "--dop" => policy.max_degree_of_parallelism = crate::parse_num(a, it.next())?,
            "--time-ms" => policy.time_budget_ms = crate::parse_num(a, it.next())?,
            "-o" | "--output" => output = Some(it.next().ok_or("-o 后面缺少文件路径")?.clone()),
            s if s.starts_with('-') => return Err(format!("bench 不认识的参数: {s}\n\n{USAGE}")),
            s => inputs.push(s.to_owned()),
        }
    }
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
    println!(
        "束宽 {}  节点上限 {}  并行度 {}  时间预算 {}",
        params.beam_width,
        params.max_nodes,
        params.dop,
        if params.time_budget_ms == 0 { "不限".to_owned() } else { format!("{} ms", params.time_budget_ms) }
    );
    let name_w = names.iter().map(|n| display_width(n)).max().unwrap_or(0).max(display_width("名字"));
    print_row(name_w, ["名字", "结果", "掉血", "展开节点", "转移数", "耗时ms"].map(str::to_owned));

    let mut records = Vec::with_capacity(files.len());
    for (path, name) in files.iter().zip(names) {
        let path_text = path.display().to_string();
        let record = match solve_one(&path_text, &policy) {
            Ok(o) => {
                print_row(
                    name_w,
                    [
                        name.clone(),
                        if o.won { "胜".to_owned() } else { "负".to_owned() },
                        o.hp_lost.to_string(),
                        o.nodes_expanded.to_string(),
                        o.transition_count.to_string(),
                        o.elapsed_ms.to_string(),
                    ],
                );
                RootRecord { name, path: path_text, error: None, outcome: Some(o) }
            }
            Err(e) => {
                println!("{}  错误: {e}", pad(&name, name_w));
                RootRecord { name, path: path_text, error: Some(e), outcome: None }
            }
        };
        records.push(record);
    }

    let summary = Summary::from_records(&records);
    println!(
        "合计: {} 根（胜 {}，负 {}，错误 {}）  掉血合计 {}  节点合计 {}  总耗时 {} ms",
        summary.roots,
        summary.won,
        summary.lost,
        summary.errors,
        summary.hp_lost_total,
        summary.nodes_total,
        summary.elapsed_ms_total
    );
    let time_limited = records
        .iter()
        .filter(|r| r.outcome.as_ref().is_some_and(|o| o.termination == "TimeLimit"))
        .count();
    if time_limited > 0 {
        eprintln!("警告: {time_limited} 根因时间预算截断（TimeLimit），结果不可复现");
    }

    let errors = summary.errors;
    let results = BenchResults { format_version: FORMAT_VERSION, search: params, roots: records, summary };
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

fn solve_one(path: &str, policy: &SearchPolicy) -> Result<RootOutcome, String> {
    let state = crate::load_root(path)?;
    let resp = SearchEngine
        .solve_state(&state, policy, &Sts2Content)
        .map_err(|e| format!("求解失败: {e}"))?;
    let actions = resp
        .actions
        .iter()
        .map(serde_json::to_value)
        .collect::<Result<Vec<_>, _>>()
        .map_err(|e| format!("动作序列化失败: {e}"))?;
    Ok(RootOutcome {
        won: resp.stats.won,
        hp_lost: resp.stats.hp_lost,
        start_hp: state.player.current_hp,
        start_max_hp: state.player.max_hp,
        nodes_expanded: resp.nodes_expanded,
        transition_count: resp.stats.transition_count,
        elapsed_ms: resp.stats.elapsed_ms,
        termination: resp.stats.termination.clone(),
        score: resp.score,
        actions,
    })
}

/// 目录展开成其中的 *.json（按文件名排序，不递归）；文件原样保留。参数之间保持给出的顺序。
fn collect_files(inputs: &[String]) -> Result<Vec<PathBuf>, String> {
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

fn root_name(path: &Path) -> String {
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

fn print_row(name_w: usize, cols: [String; 6]) {
    let [name, result, hp, nodes, trans, ms] = cols;
    println!(
        "{}  {}  {}  {}  {}  {}",
        pad(&name, name_w),
        pad(&result, 4),
        pad_left(&hp, 6),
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
