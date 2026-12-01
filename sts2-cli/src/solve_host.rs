//! `sts2 solve-host`：用子进程方式调用模组在游戏里用的求解入口；请求带时间预算时默认另做「并行重解 3 回合」。
//!
//! 上游模组在游戏里经 C ABI `sts2_rs_solve_in_combat_host_v1` 调
//! `sts2_combat_rs::host_wire::solve_in_combat_host_v1_json`（`sts2-ffi/src/host_wire.rs`）。
//! 这里调同一个函数：请求是 C# `InCombatRustKernelBridge` 序列化出的 `RustKernelRequestDto`
//! JSON，响应是 `HostSolveResponse` JSON，字段不增不减，C# 侧可直接用
//! `RustKernelWireValidator.DeserializeAndValidateResponse` 反序列化。
//!
//! **重解（默认开）**：请求的时间预算 B = max(`policy.softTimeBudgetMilliseconds`, `searchBudgetMilliseconds`) 大于 0 时，
//! 走 [`crate::refine::solve_budgeted_par_with`]：主求解与重解共用总预算 B（主求解最多占 `--main-share`，默认 0.7），
//! 到 B + 硬停余量置取消标志。每一次求解（主求解与每一路重解）都原样交给宿主入口——策略映射、导入、搜索、
//! 轨迹回放都是游戏内同一份代码，`sts2-ffi` 不改：
//!
//! - 主求解：原请求，只把软预算改成主求解的份额；
//! - 一路重解：把中途局面（根状态在进程内执行前缀得到）用 `export_live_state` 导出成请求的 `liveState`，
//!   预算改成这一轮的份额、`maxDegreeOfParallelism` 改成每路并行度，其余字段不变；
//! - 每条候选「前缀 + 新后缀」（轨迹转换回 Rust 动作）从**原根**进程内回放、按 v2 口径打分（计价策略同评测裁判：
//!   默认策略 + 请求的 `isNonFinalAct3Boss` 与资源定价 `policy.pricing`），回放与宿主声称不一致的候选不采纳；严格更好才换；
//! - 采纳了重解的候选时，响应的 `actions` / `turnOutcomes` / `potionUses` 由「前缀那段（上一条路线的宿主轨迹）+
//!   后缀那段（这一路的宿主轨迹）」拼成（按回合切开，切点是回合开头），`terminal` 取后缀那一路的、再把相对根的
//!   累计量（累计掉血、回血、本场预计掉血、洗牌次数）按进程内回放到终局的状态改正；`expandedNodes` 等计数为合计。
//!
//! 没采纳时响应就是主求解的宿主响应（只把节点等计数改成合计、`totalElapsedMilliseconds` 改成全程墙钟）。
//! 主求解本身失败 / 被取消 / 超时，或轨迹转换失败时，原样交回主求解的宿主响应。
//! `--no-refine`（或 `--refine-turns 0`）时与原来完全相同：原样调一次宿主入口。
//!
//! 与游戏内的差别只在传输方式：不传进度回调。求解本身的墙钟（不含读写文件与进程启动）打到标准错误：
//! `solve_wall_ms=<毫秒>`；重解时另打一行 `refine=...` 摘要，`--refine-json F` 另写重解记录。

use serde_json::Value;
use std::sync::Mutex;
use std::sync::atomic::AtomicBool;
use std::time::Instant;
use sts2_combat_rs::host_wire::{HostActionTraceDto, HostResultDto, HostSolveRequest, HostSolveResponse, solve_in_combat_host_v1_json};
use sts2_kernel::BattleState;
use sts2_kernel::snapshot::export_live_state;
use sts2_search::{InCombatSolveResponse, PlannedAction, SearchStatistics};
use sts2_types::RunRngType;

use crate::outcome::{self, MetricKind};
use crate::refine::{self, RefineMode, RefineOpts, Solved, TimeBudget};

pub const USAGE: &str = "\
用法:
  sts2 solve-host <请求.json> [-o <响应.json>] [--no-refine] [--refine-turns N]
                  [--refine-lanes N] [--refine-lane-dop N] [--main-share X] [--grace-ms N] [--refine-json <记录.json>]

  请求带时间预算（max(policy.softTimeBudgetMilliseconds, searchBudgetMilliseconds) > 0）时默认做
  「主求解 + 并行重解 3 回合」（3 路、每路并行度 1），共用请求的时间预算，主求解最多占 --main-share（默认 0.7）；
  到预算 + --grace-ms（默认 max(50, 预算/10)）时硬停。--no-refine 或 --refine-turns 0：原样调一次宿主入口（旧行为）。
  只支持并行重解；多开局候选（--refine-openings）这里不支持（备选开局的前缀没有宿主轨迹可拼）。
";

#[derive(Clone, Debug, PartialEq)]
struct Args {
    input: String,
    output: Option<String>,
    opts: RefineOpts,
    main_share: f64,
    grace_ms: Option<u64>,
    refine_json: Option<String>,
}

fn parse_args(args: &[String]) -> Result<Args, String> {
    let mut input = None;
    let mut output = None;
    let mut opts = RefineOpts::parallel(3);
    let mut main_share = refine::DEFAULT_MAIN_SHARE;
    let mut grace_ms = None;
    let mut refine_json = None;
    let mut it = args.iter();
    while let Some(a) = it.next() {
        if opts.take(a, &mut it)? {
            continue;
        }
        match a.as_str() {
            "-o" => output = Some(it.next().ok_or("-o 缺少参数")?.clone()),
            "--no-refine" => opts.turns = 0,
            "--main-share" => main_share = crate::parse_num(a, it.next())?,
            "--grace-ms" => grace_ms = Some(crate::parse_num(a, it.next())?),
            "--refine-json" => refine_json = Some(it.next().ok_or("--refine-json 缺少参数")?.clone()),
            "-h" | "--help" => return Err(USAGE.to_owned()),
            s if s.starts_with('-') => return Err(format!("solve-host 未知选项: {s}\n\n{USAGE}")),
            s if input.is_none() => input = Some(s.to_owned()),
            s => return Err(format!("solve-host 多余参数: {s}")),
        }
    }
    if opts.openings > 0 {
        return Err("solve-host 不支持 --refine-openings（备选开局的前缀没有宿主轨迹可拼）".to_owned());
    }
    if opts.mode == RefineMode::Serial {
        return Err("solve-host 只支持并行重解（--refine-mode parallel）".to_owned());
    }
    Ok(Args { input: input.ok_or("solve-host 需要一个请求文件路径")?, output, opts, main_share, grace_ms, refine_json })
}

/// 原样调宿主入口，返回响应与求解墙钟（毫秒）。
fn solve_plain(bytes: &[u8]) -> (HostSolveResponse, f64) {
    let cancel = AtomicBool::new(false);
    let started = Instant::now();
    let resp = solve_in_combat_host_v1_json(bytes, &cancel, None);
    (resp, started.elapsed().as_secs_f64() * 1000.0)
}

/// 请求的时间预算（毫秒）：与宿主入口 `map_policy` 同一规则的前半（max(软预算, 搜索预算)），不含 `.max(1)`。
fn request_budget_ms(req: &Value) -> i64 {
    let soft = req.pointer("/policy/softTimeBudgetMilliseconds").and_then(Value::as_i64).unwrap_or(0);
    let search = req.get("searchBudgetMilliseconds").and_then(Value::as_i64).unwrap_or(0);
    soft.max(search)
}

/// 一次宿主求解的记录（重解拼接用）。
struct HostRun {
    /// 出发局面的 `liveState`（主求解为 None）。
    live: Option<Value>,
    resp: HostSolveResponse,
    actions: Vec<PlannedAction>,
}

/// 重解的结果摘要。
pub struct RefinedHost {
    pub resp: HostSolveResponse,
    pub solved: Option<Solved>,
    /// 为什么没做重解 / 为什么退回主求解的响应（做了且正常时 None）。
    pub fallback: Option<String>,
}

fn live_value(s: &BattleState) -> Result<Value, String> {
    let live = export_live_state(s).map_err(|e| format!("导出中途局面失败: {e}"))?;
    serde_json::to_value(live).map_err(|e| format!("序列化中途局面失败: {e}"))
}

/// 从根执行全部动作到终局（战斗可在最后一步结束）。
fn final_state(root: &BattleState, actions: &[PlannedAction]) -> Result<BattleState, String> {
    let mut s = root.clone();
    for (i, a) in actions.iter().enumerate() {
        outcome::apply(&mut s, a).map_err(|e| format!("第 {} 步执行失败: {e}", i + 1))?;
    }
    Ok(s)
}

/// 主求解 + 重解（见模块说明）。`bytes` 是原请求。
pub fn solve_refined(bytes: &[u8], opts: &RefineOpts, main_share: f64, grace_ms: Option<u64>) -> RefinedHost {
    let started = Instant::now();
    let plain = |why: String| {
        let (resp, _) = solve_plain(bytes);
        RefinedHost { resp, solved: None, fallback: Some(why) }
    };
    if opts.turns == 0 {
        return plain("未开重解".to_owned());
    }
    let Ok(req_v) = serde_json::from_slice::<Value>(bytes) else { return plain("请求不是 JSON（交给宿主入口报错）".to_owned()) };
    let Ok(req) = serde_json::from_value::<HostSolveRequest>(req_v.clone()) else {
        return plain("请求解析失败（交给宿主入口报错）".to_owned());
    };
    let b = request_budget_ms(&req_v);
    if b <= 0 {
        return plain("请求没有时间预算".to_owned());
    }
    let Some(obj) = req_v.as_object().cloned() else { return plain("请求不是 JSON 对象".to_owned()) };
    let root = match crate::teacher::root_from_host_request(obj) {
        Ok(r) => r,
        Err(e) => return plain(format!("根状态导入失败（交给宿主入口报错）: {e}")),
    };
    let budget = match TimeBudget::new(b as u64, main_share, grace_ms.unwrap_or_else(|| TimeBudget::default_grace_ms(b as u64))) {
        Ok(x) => x,
        Err(e) => return plain(e),
    };
    // 计价策略同评测裁判（teacher-convert）：默认策略 + 请求的 isNonFinalAct3Boss 与资源定价 policy.pricing
    // （定价是这一场的目标函数，重解挑路线的口径必须与求解器一致）
    let mut metric_policy = crate::bench::bench_base_policy();
    metric_policy.is_non_final_act3_boss = req.is_non_final_act3_boss.unwrap_or(false);
    if let Some(pr) = req_v.pointer("/policy/pricing").filter(|v| !v.is_null()) {
        match serde_json::from_value(pr.clone()) {
            Ok(p) => metric_policy.pricing = p,
            Err(e) => return plain(format!("policy.pricing 解析失败（交给宿主入口报错）: {e}")),
        }
    }
    let overall = req.overall_timeout_milliseconds.max(0) as u64;
    let runs: Mutex<Vec<HostRun>> = Mutex::new(Vec::new());
    let solver = |s: &BattleState, p: &sts2_search::SearchPolicy, cancel: &AtomicBool| -> Result<InCombatSolveResponse, String> {
        let is_main = std::ptr::eq(s, &root);
        let mut r = req_v.clone();
        let ms = p.time_budget_ms.max(1) as i64;
        r["searchBudgetMilliseconds"] = ms.into();
        if let Some(pol) = r.get_mut("policy").and_then(Value::as_object_mut) {
            pol.insert("softTimeBudgetMilliseconds".into(), ms.into());
        }
        if overall > 0 {
            let left = overall.saturating_sub(started.elapsed().as_millis() as u64).max(1);
            r["overallTimeoutMilliseconds"] = (left.min(i32::MAX as u64) as i64).into();
        }
        let live = if is_main {
            None
        } else {
            let lv = live_value(s)?;
            r["liveState"] = lv.clone();
            r["maxDegreeOfParallelism"] = (p.max_degree_of_parallelism as i64).into();
            r["requestId"] = format!("{}-refine", req.request_id).into();
            Some(lv)
        };
        let body = serde_json::to_vec(&r).map_err(|e| format!("请求序列化失败: {e}"))?;
        let resp = solve_in_combat_host_v1_json(&body, cancel, None);
        let res = resp.result.clone().or_else(|| resp.best_so_far.clone());
        let keep = |actions: Vec<PlannedAction>| runs.lock().unwrap_or_else(|e| e.into_inner()).push(HostRun { live: live.clone(), resp: resp.clone(), actions });
        let Some(res) = res else {
            if is_main {
                keep(Vec::new());
            }
            return Err(format!("宿主入口 {}: {}", resp.outcome, resp.error.clone().unwrap_or_default()));
        };
        let conv = crate::teacher::convert_with(s, "hostRequest", &res.actions, &metric_policy);
        if !conv.ok || conv.actions.len() != res.actions.len() {
            if is_main {
                keep(Vec::new());
            }
            return Err(format!("宿主轨迹转换失败: {}", conv.fail_reason.unwrap_or_default()));
        }
        keep(conv.actions.clone());
        let t = &res.terminal;
        Ok(InCombatSolveResponse {
            actions: conv.actions,
            score: 0,
            nodes_expanded: res.expanded_nodes.max(0) as usize,
            terminal_cards_hint: Vec::new(),
            stats: SearchStatistics {
                won: t.all_enemies_dead,
                hp_lost: s.player.cumulative_hp_lost + t.cumulative_player_hp_lost,
                transition_count: res.transition_count.unwrap_or(0).max(0) as u64,
                elapsed_ms: res.search_elapsed_milliseconds.max(0.0) as u64,
                termination: if resp.outcome == "Succeeded" { t.search_boundary.clone() } else { resp.outcome.clone() },
                ..Default::default()
            },
        })
    };
    let solved = refine::solve_budgeted_par_with(&root, &metric_policy, opts, MetricKind::V2, &budget, &solver);
    let mut runs = runs.into_inner().unwrap_or_else(|e| e.into_inner());
    let main_idx = runs.iter().position(|r| r.live.is_none());
    let Some(main_idx) = main_idx else {
        // 主求解根本没跑到宿主入口（不应发生）：退回原样调用
        return plain("主求解没有记录".to_owned());
    };
    let main_run = runs.swap_remove(main_idx);
    let elapsed_ms = started.elapsed().as_secs_f64() * 1000.0;
    let mut main_resp = main_run.resp.clone();
    let solved = match solved {
        Ok(s) if main_resp.outcome == "Succeeded" && main_resp.result.is_some() => s,
        Ok(s) => return RefinedHost { resp: main_resp, solved: Some(s), fallback: Some("主求解不是 Succeeded，原样交回".to_owned()) },
        Err(e) => return RefinedHost { resp: main_resp, solved: None, fallback: Some(e) },
    };
    match stitch(&root, &main_run, &runs, &solved, req.prior_battle_hp_lost) {
        Ok(result) => {
            main_resp.result = Some(result);
            main_resp.total_elapsed_milliseconds = elapsed_ms;
            RefinedHost { resp: main_resp, solved: Some(solved), fallback: None }
        }
        Err(e) => {
            main_resp.total_elapsed_milliseconds = elapsed_ms;
            RefinedHost { resp: main_resp, solved: Some(solved), fallback: Some(format!("拼接失败，交回主求解: {e}")) }
        }
    }
}

/// 按被采纳的重解依次拼出最终路线的宿主结果。
fn stitch(root: &BattleState, main: &HostRun, runs: &[HostRun], solved: &Solved, prior_loss: i32) -> Result<HostResultDto, String> {
    let mut res = main.resp.result.clone().ok_or("主求解没有结果")?;
    let mut actions = main.actions.clone();
    let info = solved.refine.as_ref();
    let adopted = info.map(|i| i.steps.iter().filter(|s| s.adopted).collect::<Vec<_>>()).unwrap_or_default();
    for st in &adopted {
        let k = st.prefix_len;
        if k > actions.len() || res.actions.len() != actions.len() {
            return Err(format!("前缀 {k} 超出路线"));
        }
        let mut mid = root.clone();
        for a in &actions[..k] {
            outcome::apply(&mut mid, a).map_err(|e| format!("前缀执行失败: {e}"))?;
        }
        let lv = live_value(&mid)?;
        let run = runs.iter().find(|r| r.live.as_ref() == Some(&lv)).ok_or("找不到这一路的宿主响应")?;
        let lane = run.resp.result.clone().or_else(|| run.resp.best_so_far.clone()).ok_or("这一路没有结果")?;
        let split_turn = mid.player.turn_number.max(1);
        let mut acts: Vec<HostActionTraceDto> = res.actions[..k].to_vec();
        acts.extend(lane.actions.iter().cloned());
        let mut turns: Vec<_> = res.turn_outcomes.iter().filter(|t| t.turn < split_turn).cloned().collect();
        turns.extend(lane.turn_outcomes.iter().cloned());
        let mut pots: Vec<_> = res.potion_uses.iter().filter(|p| p.turn.is_some_and(|t| t < split_turn)).cloned().collect();
        pots.extend(lane.potion_uses.iter().cloned());
        res.actions = acts;
        res.turn_outcomes = turns;
        res.potion_uses = pots;
        res.terminal = lane.terminal.clone();
        res.observed_peak_parallelism = res.observed_peak_parallelism.max(lane.observed_peak_parallelism);
        actions = actions[..k].iter().chain(run.actions.iter()).cloned().collect();
    }
    if actions != solved.actions {
        return Err("拼出的路线与重解的最终路线不一致".to_owned());
    }
    if !adopted.is_empty() {
        // 相对根的累计量按进程内回放到终局的状态改正（后缀那一路的宿主响应是相对中途局面算的）
        let end = final_state(root, &actions)?;
        let loss = (end.player.cumulative_hp_lost - root.player.cumulative_hp_lost).max(0);
        let t = &mut res.terminal;
        t.cumulative_player_hp_lost = loss;
        t.recovered_player_hp = (end.player.current_hp - root.player.current_hp + loss).max(0);
        t.projected_battle_hp_lost = prior_loss + loss;
        t.shuffles_crossed = (end.run_rngs.get(RunRngType::Shuffle).counter - root.run_rngs.get(RunRngType::Shuffle).counter).max(0);
    }
    res.expanded_nodes = solved.nodes_total as i64;
    res.expanded_parents = Some(solved.nodes_total as i64);
    res.transition_count = Some(solved.transition_count_total as i64);
    res.search_elapsed_milliseconds = solved.elapsed_ms_total as f64;
    Ok(res)
}

pub fn cmd_solve_host(args: &[String]) -> Result<(), String> {
    let a = parse_args(args)?;
    let bytes = std::fs::read(&a.input).map_err(|e| format!("读取 {}: {e}", a.input))?;
    let started = Instant::now();
    let r = solve_refined(&bytes, &a.opts, a.main_share, a.grace_ms);
    let wall_ms = started.elapsed().as_secs_f64() * 1000.0;
    let text = serde_json::to_string(&r.resp).map_err(|e| format!("序列化失败: {e}"))?;
    match &a.output {
        Some(p) => std::fs::write(p, text).map_err(|e| format!("写入 {p}: {e}"))?,
        None => println!("{text}"),
    }
    eprintln!("solve_wall_ms={wall_ms:.3} outcome={}", r.resp.outcome);
    if let Some(s) = &r.solved {
        let info = s.refine.as_ref();
        eprintln!(
            "refine={} turns={} solves={} adopted={} rounds={} nodes={} criticalPathNodes={} stoppedBy={} hardStopped={}{}",
            if a.opts.mode == RefineMode::Parallel { "parallel" } else { "serial" },
            a.opts.turns,
            info.map_or(0, |i| i.solves),
            info.map_or(0, |i| i.steps.iter().filter(|x| x.adopted).count()),
            info.and_then(|i| i.rounds).unwrap_or(0),
            s.nodes_total,
            info.and_then(|i| i.critical_path_nodes).unwrap_or(s.nodes_total),
            s.timing.as_ref().map_or("-", |t| t.stopped_by.as_str()),
            s.timing.as_ref().is_some_and(|t| t.hard_stopped),
            r.fallback.as_ref().map_or(String::new(), |f| format!(" fallback={f}")),
        );
    } else if let Some(f) = &r.fallback {
        eprintln!("refine=off reason={f}");
    }
    if let Some(p) = &a.refine_json {
        let v = serde_json::json!({
            "refine": r.solved.as_ref().and_then(|s| s.refine.clone()),
            "timing": r.solved.as_ref().and_then(|s| s.timing.clone()),
            "finalOutcome": r.solved.as_ref().map(|s| s.final_outcome.clone()),
            "nodesExpandedTotal": r.solved.as_ref().map(|s| s.nodes_total),
            "fallback": r.fallback,
        });
        std::fs::write(p, serde_json::to_string_pretty(&v).unwrap_or_default()).map_err(|e| format!("写入 {p}: {e}"))?;
    }
    Ok(())
}

#[cfg(test)]
mod tests {
    use super::*;

    fn s(v: &[&str]) -> Vec<String> {
        v.iter().map(|x| (*x).to_owned()).collect()
    }

    #[test]
    fn args() {
        let a = parse_args(&s(&["a.json"])).unwrap();
        assert_eq!((a.input.as_str(), a.output.clone()), ("a.json", None));
        // 默认：并行重解 3 回合、3 路、每路并行度 1
        assert_eq!(a.opts, RefineOpts::parallel(3));
        assert_eq!(a.main_share, refine::DEFAULT_MAIN_SHARE);
        let b = parse_args(&s(&["a.json", "-o", "b.json", "--no-refine"])).unwrap();
        assert_eq!(b.output.as_deref(), Some("b.json"));
        assert_eq!(b.opts.turns, 0);
        let c = parse_args(&s(&["a.json", "--refine-lanes", "2", "--refine-turns", "2", "--main-share", "0.5"])).unwrap();
        assert_eq!((c.opts.lanes, c.opts.turns, c.main_share), (2, 2, 0.5));
        assert!(parse_args(&s(&["a.json", "--refine-mode", "serial"])).is_err());
        assert!(parse_args(&s(&[])).is_err());
        assert!(parse_args(&s(&["a", "b"])).is_err());
        assert!(parse_args(&s(&["a", "--x"])).is_err());
        assert!(parse_args(&s(&["a", "-o"])).is_err());
        assert!(parse_args(&s(&["a", "--refine-openings", "1"])).is_err());
        assert!(parse_args(&s(&["a", "--refine-lanes", "9"])).is_err());
    }

    /// 坏请求走入口自己的失败响应，不崩溃，响应仍能序列化成 C# 认得的形状（重解开着也一样）。
    #[test]
    fn invalid_request_is_failed_response() {
        for opts in [RefineOpts::parallel(0), RefineOpts::parallel(3)] {
            let r = solve_refined(b"{not json", &opts, 0.7, None);
            assert_eq!(r.resp.outcome, "Failed");
            assert!(r.resp.result.is_none());
            let v = serde_json::to_value(&r.resp).unwrap();
            for k in ["abiVersion", "outcome", "error", "result", "bestSoFar", "effectiveDegreeOfParallelism", "totalElapsedMilliseconds"] {
                assert!(v.get(k).is_some(), "缺 {k}");
            }
        }
    }

    /// 测试用请求：节点上限压小、时间预算放大（不会撞时间，结果确定）。
    fn small_request(name: &str, nodes: i64) -> Vec<u8> {
        let path = format!("{}/../corpus/restored/host-requests/{name}.json", env!("CARGO_MANIFEST_DIR"));
        let mut v: Value = serde_json::from_slice(&std::fs::read(path).unwrap()).unwrap();
        v["policy"]["maxExpandedNodes"] = nodes.into();
        v["policy"]["useBeamWidthPortfolio"] = false.into();
        v["policy"]["beamWidth"] = 12.into();
        v["searchBudgetMilliseconds"] = 600_000.into();
        v["policy"]["softTimeBudgetMilliseconds"] = 600_000.into();
        v["overallTimeoutMilliseconds"] = 0.into();
        v["maxDegreeOfParallelism"] = 1.into();
        serde_json::to_vec(&v).unwrap()
    }

    /// 重解开着：响应仍是 Succeeded、轨迹从原根转换回放通过，终局不比主求解差；拼出的轨迹转换回来就是最终路线；
    /// 关着时与直接调宿主入口逐字相同（除墙钟）。
    #[test]
    fn refined_host_response_replays_and_is_not_worse() {
        let mut adopted_any = false;
        // 宿主入口自己不支持的请求（q001-q02 有内核不认的遗物）：原样交回宿主入口的响应
        let cm = solve_refined(&small_request("q001-q02-regent-queen-boss", 4000), &RefineOpts::parallel(3), 0.7, None);
        assert_eq!(cm.resp.outcome, "CapabilityMiss");
        assert!(cm.fallback.is_some());
        for name in ["q001-q01-defect-the-insatiable-boss", "q001-q03-silent-aeonglass-boss", "q001-q05-ironclad-test-subject-boss", "q001-q08-ironclad-ovicopter-normal"] {
            let bytes = small_request(name, 4000);
            let (plain, _) = solve_plain(&bytes);
            let off = solve_refined(&bytes, &RefineOpts::parallel(0), 0.7, None);
            let strip = |mut r: HostSolveResponse| {
                r.total_elapsed_milliseconds = 0.0;
                if let Some(x) = r.result.as_mut() {
                    x.search_elapsed_milliseconds = 0.0;
                }
                serde_json::to_value(r).unwrap()
            };
            assert_eq!(strip(plain.clone()), strip(off.resp), "{name}");
            let on = solve_refined(&bytes, &RefineOpts::parallel(3), 0.7, None);
            assert!(on.fallback.is_none(), "{name}: {:?}", on.fallback);
            assert_eq!(on.resp.outcome, "Succeeded");
            let solved = on.solved.as_ref().unwrap();
            let info = solved.refine.as_ref().unwrap();
            adopted_any |= info.steps.iter().any(|s| s.adopted);
            let obj = serde_json::from_slice::<Value>(&bytes).unwrap().as_object().cloned().unwrap();
            let root = crate::teacher::root_from_host_request(obj).unwrap();
            let mp = crate::bench::bench_base_policy();
            let res = on.resp.result.as_ref().unwrap();
            let conv = crate::teacher::convert_with(&root, "hostRequest", &res.actions, &mp);
            assert!(conv.ok, "{name}: {:?}", conv.fail_reason);
            assert_eq!(conv.actions, solved.actions, "{name}");
            let fo = conv.final_outcome.unwrap();
            assert!(fo.replay.ok);
            let base = crate::teacher::convert_with(&root, "hostRequest", &plain.result.as_ref().unwrap().actions, &mp).final_outcome.unwrap();
            let k = |f: &outcome::FinalOutcome| (f.metric_won, f.metric_v2.as_ref().unwrap().adjusted_centi);
            assert!(k(&fo) >= k(&base), "{name}");
            // 节点为合计
            assert_eq!(res.expanded_nodes as usize, solved.nodes_total);
            // 终局字段与进程内回放一致
            let end = final_state(&root, &solved.actions).unwrap();
            assert_eq!(res.terminal.player_hp, end.player.current_hp);
            assert_eq!(res.terminal.cumulative_player_hp_lost, (end.player.cumulative_hp_lost - root.player.cumulative_hp_lost).max(0));
            let turns: Vec<i32> = res.turn_outcomes.iter().map(|t| t.turn).collect();
            let mut sorted = turns.clone();
            sorted.sort();
            sorted.dedup();
            assert_eq!(turns, sorted, "{name}: 回合结果要按回合递增且不重复");
        }
        assert!(adopted_any, "测试请求里没有一根采纳了重解，拼接路径没测到");
    }
}
