//! 策略实验台：按场景直接建局，用一份对 `SearchPolicy::default()` 的部分覆盖求解一批根，
//! 输出与 `sts2 bench -o` 兼容的结果 JSON（另带完整生效策略）。

#[path = "../../../sts2-cli/src/scenario.rs"]
#[allow(dead_code)]
mod scenario;

use serde::{Deserialize, Serialize};
use serde_json::Value;
use std::path::{Path, PathBuf};
use std::process::ExitCode;
use std::time::Instant;
use sts2_content::Sts2Content;
use sts2_search::{SearchEngine, SearchPolicy};

const USAGE: &str = "\
用法:
  policy-lab <场景目录或文件...> --policy <策略.json> [-o results.json] [--dop N]
             [--beam N] [--nodes N] [--time-ms N] [--print-policy]

  路径：目录取其中所有 *.json（按文件名排序，不递归），或单个场景文件，可给多个。
        只接受场景文件（顶层有 deck 和 enemies），根状态 JSON 会报错。
  --policy  对默认策略的部分覆盖（JSON 对象）。基准是 SearchPolicy::default() 但
            timeBudgetMs = 0（与 sts2 bench 相同）。不认识的键报错。
  --dop/--beam/--nodes/--time-ms  在策略文件之后再覆盖对应字段（可省）。
  --print-policy  只打印生效策略 JSON 后退出（可不给路径）。
  -o PATH   写出结果 JSON（sts2 bench 格式 + policy 字段）
";

const FORMAT_VERSION: u32 = 1;

// ---- 与 sts2-cli/src/bench.rs 相同的结果格式 ----

#[derive(Clone, Debug, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
struct SearchParams {
    beam_width: usize,
    max_nodes: usize,
    dop: usize,
    time_budget_ms: u64,
}

#[derive(Clone, Debug, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
struct RootOutcome {
    won: bool,
    hp_lost: i32,
    start_hp: i32,
    start_max_hp: i32,
    nodes_expanded: usize,
    transition_count: u64,
    elapsed_ms: u64,
    termination: String,
    score: i64,
    actions: Vec<Value>,
}

#[derive(Clone, Debug, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
struct RootRecord {
    name: String,
    path: String,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    error: Option<String>,
    #[serde(flatten)]
    outcome: Option<RootOutcome>,
}

#[derive(Clone, Debug, Default, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
struct Summary {
    roots: usize,
    won: usize,
    lost: usize,
    errors: usize,
    hp_lost_total: i64,
    nodes_total: u64,
    elapsed_ms_total: u64,
}

#[derive(Clone, Debug, Serialize)]
#[serde(rename_all = "camelCase")]
struct LabResults {
    format_version: u32,
    search: SearchParams,
    roots: Vec<RootRecord>,
    summary: Summary,
    // ---- 以下为实验台附加字段，sts2 compare / reference.py 不读 ----
    policy_file: Option<String>,
    policy_overrides: Value,
    policy: Value,
    wall_ms: u64,
}

impl Summary {
    fn from_records(records: &[RootRecord]) -> Self {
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

// ---- 策略合并 ----

/// 基准策略：默认值，但不限时（与 `sts2 bench` 一致）。
fn base_policy() -> SearchPolicy {
    SearchPolicy { time_budget_ms: 0, ..SearchPolicy::default() }
}

/// 把 `over` 合并进 `base`：对象逐键递归，键必须在 `base` 里存在；其它值整体替换。
fn merge(base: &mut Value, over: &Value, path: &str) -> Result<(), String> {
    match (base, over) {
        (Value::Object(b), Value::Object(o)) => {
            for (k, v) in o {
                let sub = format!("{path}.{k}");
                let Some(slot) = b.get_mut(k) else {
                    let known: Vec<&str> = b.keys().map(String::as_str).collect();
                    return Err(format!("不认识的策略键 {sub}（这一层可用的键: {}）", known.join(", ")));
                };
                merge(slot, v, &sub)?;
            }
            Ok(())
        }
        (b, o) => {
            *b = o.clone();
            Ok(())
        }
    }
}

/// 找出两个 JSON 值第一处不同的位置。
fn first_diff(a: &Value, b: &Value, path: &str) -> Option<String> {
    match (a, b) {
        (Value::Object(x), Value::Object(y)) => {
            for (k, v) in x {
                match y.get(k) {
                    Some(w) => {
                        if let Some(d) = first_diff(v, w, &format!("{path}.{k}")) {
                            return Some(d);
                        }
                    }
                    None => return Some(format!("{path}.{k}（反序列化后消失：不认识的键）")),
                }
            }
            y.keys().find(|k| !x.contains_key(*k)).map(|k| format!("{path}.{k}"))
        }
        (Value::Array(x), Value::Array(y)) if x.len() == y.len() => {
            x.iter().zip(y).enumerate().find_map(|(i, (v, w))| first_diff(v, w, &format!("{path}[{i}]")))
        }
        _ if a == b => None,
        _ => Some(format!("{path}（写的是 {a}，反序列化后是 {b}）")),
    }
}

fn load_policy(overrides: &Value) -> Result<(SearchPolicy, Value), String> {
    if !overrides.is_object() {
        return Err("策略文件顶层必须是 JSON 对象".to_owned());
    }
    let mut merged = serde_json::to_value(base_policy()).map_err(|e| format!("序列化默认策略: {e}"))?;
    merge(&mut merged, overrides, "policy")?;
    let policy: SearchPolicy =
        serde_json::from_value(merged.clone()).map_err(|e| format!("策略反序列化失败: {e}"))?;
    let back = serde_json::to_value(&policy).map_err(|e| format!("序列化生效策略: {e}"))?;
    // 嵌套在整体替换的值里（如 null → 对象）的未知键会被 serde 静默丢掉；这里抓出来。
    if let Some(d) = first_diff(&merged, &back, "policy") {
        return Err(format!("策略覆盖没有原样生效: {d}"));
    }
    Ok((policy, back))
}

// ---- 求解 ----

fn read_file(path: &str) -> Result<Vec<u8>, String> {
    std::fs::read(path).map_err(|e| format!("读取 {path}: {e}"))
}

fn load_scenario_root(path: &str) -> Result<sts2_kernel::BattleState, String> {
    let value: Value =
        serde_json::from_slice(&read_file(path)?).map_err(|e| format!("{path}: JSON 解析失败: {e}"))?;
    if value.get("deck").is_none() || value.get("enemies").is_none() {
        return Err(format!("{path}: 不是场景文件（实验台只按场景直接建局，不接受根状态 JSON）"));
    }
    let sc: scenario::Scenario =
        serde_json::from_value(value).map_err(|e| format!("{path}: 场景解析失败: {e}"))?;
    scenario::build(&sc)
}

fn solve_one(path: &str, policy: &SearchPolicy) -> Result<RootOutcome, String> {
    let state = load_scenario_root(path)?;
    let resp = SearchEngine.solve_state(&state, policy, &Sts2Content).map_err(|e| format!("求解失败: {e}"))?;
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

fn collect_files(inputs: &[String]) -> Result<Vec<PathBuf>, String> {
    let mut files = Vec::new();
    for input in inputs {
        let p = Path::new(input);
        if p.is_dir() {
            let mut found = Vec::new();
            for entry in std::fs::read_dir(p).map_err(|e| format!("读取目录 {input}: {e}"))? {
                let path = entry.map_err(|e| format!("读取目录 {input}: {e}"))?.path();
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

fn parse_num<T: std::str::FromStr>(flag: &str, v: Option<&String>) -> Result<T, String> {
    let v = v.ok_or_else(|| format!("{flag} 后面缺少数值"))?;
    v.parse().map_err(|_| format!("{flag} 的值不是合法数字: {v}"))
}

fn run(args: &[String]) -> Result<(), String> {
    let mut inputs = Vec::new();
    let mut output = None;
    let mut policy_file = None;
    let mut dop: Option<usize> = None;
    let mut beam: Option<usize> = None;
    let mut nodes: Option<usize> = None;
    let mut time_ms: Option<u64> = None;
    let mut print_policy = false;
    let mut it = args.iter();
    while let Some(a) = it.next() {
        match a.as_str() {
            "-h" | "--help" => {
                print!("{USAGE}");
                return Ok(());
            }
            "--policy" => policy_file = Some(it.next().ok_or("--policy 后面缺少文件路径")?.clone()),
            "-o" | "--output" => output = Some(it.next().ok_or("-o 后面缺少文件路径")?.clone()),
            "--dop" => dop = Some(parse_num(a, it.next())?),
            "--beam" => beam = Some(parse_num(a, it.next())?),
            "--nodes" => nodes = Some(parse_num(a, it.next())?),
            "--time-ms" => time_ms = Some(parse_num(a, it.next())?),
            "--print-policy" => print_policy = true,
            s if s.starts_with('-') => return Err(format!("不认识的参数: {s}\n\n{USAGE}")),
            s => inputs.push(s.to_owned()),
        }
    }
    let policy_path = policy_file.ok_or(format!("需要 --policy\n\n{USAGE}"))?;
    let mut overrides: Value = serde_json::from_slice(&read_file(&policy_path)?)
        .map_err(|e| format!("{policy_path}: JSON 解析失败: {e}"))?;
    // 命令行参数并进覆盖表，使结果里的 policyOverrides 如实反映全部改动。
    if let Some(obj) = overrides.as_object_mut() {
        if let Some(v) = dop {
            obj.insert("maxDegreeOfParallelism".into(), v.into());
        }
        if let Some(v) = beam {
            obj.insert("beamWidth".into(), v.into());
        }
        if let Some(v) = nodes {
            obj.insert("maxNodes".into(), v.into());
        }
        if let Some(v) = time_ms {
            obj.insert("timeBudgetMs".into(), v.into());
        }
    }
    let (policy, policy_value) = load_policy(&overrides).map_err(|e| format!("{policy_path}: {e}"))?;
    if print_policy {
        println!("{}", serde_json::to_string_pretty(&policy_value).unwrap());
        return Ok(());
    }
    if inputs.is_empty() {
        return Err(format!("需要至少一个场景路径\n\n{USAGE}"));
    }
    let files = collect_files(&inputs)?;
    if files.is_empty() {
        return Err("给出的路径里没有 .json 文件".to_owned());
    }
    let names: Vec<String> = files.iter().map(|p| root_name(p)).collect();
    for (i, n) in names.iter().enumerate() {
        if names[..i].contains(n) {
            return Err(format!("根名字重复: {n}"));
        }
    }
    let params = SearchParams {
        beam_width: policy.beam_width,
        max_nodes: policy.max_nodes,
        dop: policy.max_degree_of_parallelism,
        time_budget_ms: policy.time_budget_ms,
    };
    println!(
        "策略 {policy_path}  覆盖 {}  束宽 {}  节点上限 {}  并行度 {}  时间预算 {}",
        overrides,
        params.beam_width,
        params.max_nodes,
        params.dop,
        if params.time_budget_ms == 0 { "不限".to_owned() } else { format!("{} ms", params.time_budget_ms) }
    );
    let t0 = Instant::now();
    let mut records = Vec::with_capacity(files.len());
    for (path, name) in files.iter().zip(names) {
        let path_text = path.display().to_string();
        let record = match solve_one(&path_text, &policy) {
            Ok(o) => {
                println!(
                    "{name}  {}  掉血 {}  节点 {}  {} ms  {}",
                    if o.won { "胜" } else { "负" },
                    o.hp_lost,
                    o.nodes_expanded,
                    o.elapsed_ms,
                    o.termination
                );
                RootRecord { name, path: path_text, error: None, outcome: Some(o) }
            }
            Err(e) => {
                println!("{name}  错误: {e}");
                RootRecord { name, path: path_text, error: Some(e), outcome: None }
            }
        };
        records.push(record);
    }
    let wall_ms = t0.elapsed().as_millis() as u64;
    let summary = Summary::from_records(&records);
    println!(
        "合计: {} 根（胜 {}，负 {}，错误 {}）  掉血合计 {}  节点合计 {}  墙钟 {} ms",
        summary.roots, summary.won, summary.lost, summary.errors, summary.hp_lost_total, summary.nodes_total, wall_ms
    );
    let mut terms: Vec<(String, usize)> = Vec::new();
    for r in records.iter().filter_map(|r| r.outcome.as_ref()) {
        match terms.iter_mut().find(|(t, _)| *t == r.termination) {
            Some((_, n)) => *n += 1,
            None => terms.push((r.termination.clone(), 1)),
        }
    }
    println!("终止原因: {terms:?}");
    if terms.iter().any(|(t, _)| t == "TimeLimit") {
        eprintln!("警告: 有根因时间预算截断（TimeLimit），结果不可复现");
    }
    let errors = summary.errors;
    let results = LabResults {
        format_version: FORMAT_VERSION,
        search: params,
        roots: records,
        summary,
        policy_file: Some(policy_path),
        policy_overrides: overrides,
        policy: policy_value,
        wall_ms,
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

fn main() -> ExitCode {
    let args: Vec<String> = std::env::args().skip(1).collect();
    match run(&args) {
        Ok(()) => ExitCode::SUCCESS,
        Err(e) => {
            eprintln!("错误: {e}");
            ExitCode::FAILURE
        }
    }
}
