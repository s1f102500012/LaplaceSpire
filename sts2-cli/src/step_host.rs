//! `sts2 step-host`：带宿主静态上下文的单步入口。
//!
//! `sts2 step`（即 `sts2_combat_rs::step_oracle_json`）的请求只有 `state` 和 `actions`，
//! 上游 C# 抓取的状态里没有 `actIndex/mapCol/mapRow`（`LiveStateJson` 现在有这三个可选字段，
//! 但只有 Rust 自己导出时才写），缺省时导入后为 0。
//! 求解入口 `sts2-ffi/src/host_wire.rs`（`solve_in_combat_host_v1_json`，约 1622-1628 行）是在
//! `import_live_state` 之后直接改 `static_ctx` 写进去的。`sts2-ffi` 是上游包不能改，这里照它的做法
//! 自己实现一个等价的单步：导入 → 写 `static_ctx.{act_index,map_col,map_row}` → 逐个执行动作 → 导出。
//!
//! 请求格式是 `step` 的超集：`{"state": .., "actions": [..], "actIndex"?: i32, "mapCol"?: i32, "mapRow"?: i32}`。
//! 请求里给了的值覆盖状态里的；没给的沿用状态自带的值（Rust 导出的状态带着，抓取的状态为 0）。
//! 三个字段都缺省时与 `sts2 step` 逐字节同义（同一套导入、执行、导出、`effectiveMaxEnergy` 与 `rngStreams`）。
//! 响应是 `step` 的响应再加两个顶层键（`diff-state` 只看 `state` 与 `rngStreams/outcome/won/pendingChoice`，
//! 不受影响）：
//! - `hostContext`：实际写进 `static_ctx` 的三个值；
//! - `derived.costs`：各牌堆（hand/draw/discard/exhaust/play）每张牌的实际费用，
//!   能量用 `ordering::resolve_energy_cost`（本地修正 + 全局钩子），星用 `ordering::resolve_star_cost`，
//!   写作 `"E<能量>/S<星>"`，X 费牌能量写 `EX`。供锁步对拍比较「实际费用」，与费用的内部表示无关。

use serde::Deserialize;
use serde_json::{Value, json};
use smallvec::SmallVec;
use std::sync::Arc;
use sts2_combat_rs::{OracleActionJson, OracleStepRequest, OracleStepResponse, ABI_VERSION};
use sts2_content::Sts2Content;
use sts2_kernel::snapshot::{export_live_state, export_rng_streams, import_live_state};
use sts2_kernel::state::CardTempFlags;
use sts2_kernel::{
    BattleState, CardHandle, CombatEngine, CreatureHandle, KernelError, KernelErrorKind, StepOutcome, hooks,
    ordering,
};
use sts2_types::Dec;

/// 请求里 `step` 没有的可选字段。
#[derive(Deserialize, Default)]
#[serde(rename_all = "camelCase")]
pub struct HostContext {
    pub act_index: Option<i32>,
    pub map_col: Option<i32>,
    pub map_row: Option<i32>,
}

fn error_response(code: &str, msg: String) -> OracleStepResponse {
    OracleStepResponse {
        abi_version: ABI_VERSION,
        outcome: if code == "Unsupported" { "Unsupported".to_owned() } else { "Error".to_owned() },
        won: None,
        state: None,
        rng_streams: None,
        pending_choice: None,
        error_code: Some(code.to_owned()),
        error: Some(msg),
    }
}

// 与 sts2-ffi/src/lib.rs 的同名私有函数相同。
fn run_action_with_choices<F>(
    state: &mut BattleState,
    content: &Sts2Content,
    choices: Option<Vec<Vec<usize>>>,
    run_initial: F,
) -> Result<StepOutcome, KernelError>
where
    F: FnOnce(&mut BattleState, &mut SmallVec<[Vec<usize>; 2]>) -> Result<StepOutcome, KernelError>,
{
    let mut q: SmallVec<[Vec<usize>; 2]> = choices.unwrap_or_default().into_iter().collect();
    let mut outcome = run_initial(state, &mut q)?;
    while matches!(outcome, StepOutcome::NeedsChoice(_)) && !q.is_empty() {
        let sel = q.remove(0);
        outcome = CombatEngine::resume_choice(state, content, &sel)?;
    }
    Ok(outcome)
}

/// 执行一次请求，返回（响应，导出前的最终内核状态）。逻辑与 `sts2-ffi` 的 `step_oracle_json` 一致，
/// 只在导入后多了写 `static_ctx` 这一步。
pub fn step_host(req_json: &[u8]) -> (OracleStepResponse, HostContext, Option<BattleState>) {
    let ctx: HostContext = serde_json::from_slice(req_json).unwrap_or_default();
    let req: OracleStepRequest = match serde_json::from_slice(req_json) {
        Ok(r) => r,
        Err(e) => return (error_response("InvalidRequestJson", e.to_string()), ctx, None),
    };
    let content = Sts2Content;
    let mut state: BattleState = match import_live_state(&req.state, &content) {
        Ok(s) => s,
        Err(e) => {
            let resp = match e.kind() {
                KernelErrorKind::Unsupported { kind, id } => {
                    error_response("Unsupported", format!("unsupported {kind}: {id}"))
                }
                _ => error_response("SnapshotImport", e.to_string()),
            };
            return (resp, ctx, None);
        }
    };
    if ctx.act_index.is_some() || ctx.map_col.is_some() || ctx.map_row.is_some() {
        let sc = Arc::make_mut(&mut state.static_ctx);
        if let Some(v) = ctx.act_index {
            sc.act_index = v;
        }
        if let Some(v) = ctx.map_col {
            sc.map_col = v;
        }
        if let Some(v) = ctx.map_row {
            sc.map_row = v;
        }
    }

    let mut last_outcome = StepOutcome::Completed;
    for action in req.actions {
        let step_res = match action {
            OracleActionJson::StartCombat => CombatEngine::start_combat(&mut state, &content),
            OracleActionJson::PlayCard { card_handle, target_handle, choices } => {
                run_action_with_choices(&mut state, &content, choices, |s, q| {
                    CombatEngine::play_card(
                        s,
                        &content,
                        CardHandle(card_handle as u32),
                        target_handle.map(|h| CreatureHandle(h as u32)),
                        q,
                    )
                })
            }
            OracleActionJson::UsePotion { potion_slot, target_handle, choices } => {
                run_action_with_choices(&mut state, &content, choices, |s, q| {
                    CombatEngine::use_potion(s, &content, potion_slot, target_handle.map(|h| CreatureHandle(h as u32)), q)
                })
            }
            OracleActionJson::EndTurn { choices } => {
                run_action_with_choices(&mut state, &content, choices, |s, _q| CombatEngine::end_player_turn(s, &content))
            }
            OracleActionJson::ResumeChoice { selected_indices } => {
                CombatEngine::resume_choice(&mut state, &content, &selected_indices)
            }
        };
        match step_res {
            Ok(outcome) => {
                last_outcome = outcome;
                if matches!(last_outcome, StepOutcome::NeedsChoice(_) | StepOutcome::CombatEnded { .. }) {
                    break;
                }
            }
            Err(e) => {
                let resp = match e.kind() {
                    KernelErrorKind::Unsupported { kind, id } => {
                        error_response("Unsupported", format!("unsupported {kind}: {id}"))
                    }
                    _ => error_response("ExecutionError", e.to_string()),
                };
                return (resp, ctx, None);
            }
        }
    }

    let mut exported = match export_live_state(&state) {
        Ok(s) => s,
        Err(e) => return (error_response("ExportError", e.to_string()), ctx, None),
    };
    let base_max = Dec::from_i32(state.player.max_energy);
    if let Ok(eff) = hooks::modify_max_energy(&mut state, &content, base_max) {
        if let Ok(eff_i32) = eff.to_i32_trunc() {
            exported.player.effective_max_energy = Some(eff_i32);
        }
    }
    let rng_streams = export_rng_streams(&state);
    let (outcome, won, pending) = match last_outcome {
        StepOutcome::Completed => ("Ok", None, None),
        StepOutcome::NeedsChoice(req) => {
            // LiveStateJson 不含待选项与续行帧（导入时写死为空），这份 state 不能再单独喂回来。
            eprintln!(
                "警告: 停在待选项上（来源 {}）。响应里的 state 不含待选项，再作为请求的 state 导入会丢掉这次选择及其后续效果；请在同一个请求里接着给 ResumeChoice。",
                req.source_id
            );
            ("NeedsChoice", None, Some(*req))
        }
        StepOutcome::CombatEnded { won } => ("CombatEnded", Some(won), None),
    };
    let resp = OracleStepResponse {
        abi_version: ABI_VERSION,
        outcome: outcome.to_owned(),
        won,
        state: Some(exported),
        rng_streams: Some(rng_streams),
        pending_choice: pending,
        error_code: None,
        error: None,
    };
    (resp, ctx, Some(state))
}

/// 各牌堆每张牌的实际费用（见模块注释）。在状态的副本上算，不影响已导出的结果。
pub fn derived_costs(state: &BattleState) -> Value {
    let content = Sts2Content;
    let mut s = state.clone();
    let piles: [(&str, Vec<CardHandle>); 5] = [
        ("hand", s.player.hand.clone()),
        ("draw", s.player.draw.clone()),
        ("discard", s.player.discard.clone()),
        ("exhaust", s.player.exhaust.clone()),
        ("play", s.player.play.clone()),
    ];
    let mut out = serde_json::Map::new();
    for (name, handles) in piles {
        let list: Vec<Value> = handles
            .iter()
            .map(|&h| {
                let is_x = s.card(h).is_some_and(|c| c.temp_flags.contains(CardTempFlags::COSTS_X_ENERGY));
                let e = if is_x {
                    "EX".to_owned()
                } else {
                    match ordering::resolve_energy_cost(&mut s, &content, h) {
                        Ok(v) => format!("E{v}"),
                        Err(_) => "E?".to_owned(),
                    }
                };
                let st = match ordering::resolve_star_cost(&mut s, &content, h) {
                    Ok(v) => format!("S{v}"),
                    Err(_) => "S?".to_owned(),
                };
                Value::String(format!("{e}/{st}"))
            })
            .collect();
        out.insert(name.to_owned(), Value::Array(list));
    }
    Value::Object(out)
}

pub fn cmd_step_host(args: &[String]) -> Result<(), String> {
    let [path] = args else {
        return Err("step-host 需要且只需要一个请求文件路径".to_owned());
    };
    let bytes = std::fs::read(path).map_err(|e| format!("读取 {path}: {e}"))?;
    let (resp, ctx, final_state) = step_host(&bytes);
    let mut v = serde_json::to_value(&resp).map_err(|e| format!("序列化失败: {e}"))?;
    if let Value::Object(o) = &mut v {
        o.insert(
            "hostContext".to_owned(),
            json!({"actIndex": ctx.act_index, "mapCol": ctx.map_col, "mapRow": ctx.map_row}),
        );
        if let Some(st) = &final_state {
            o.insert("derived".to_owned(), json!({"costs": derived_costs(st)}));
        }
    }
    let text = serde_json::to_string_pretty(&v).map_err(|e| format!("序列化失败: {e}"))?;
    println!("{text}");
    if resp.outcome == "Error" || resp.outcome == "Unsupported" {
        return Err(format!(
            "step-host 返回 {}: {}",
            resp.error_code.as_deref().unwrap_or("?"),
            resp.error.as_deref().unwrap_or("")
        ));
    }
    Ok(())
}

#[cfg(test)]
mod tests {
    use super::*;

    fn root_request() -> Option<Value> {
        // 用对拍器导出的一个真实根状态（不存在时跳过：测试不依赖本机产物以外的东西）。
        let dir = concat!(env!("CARGO_MANIFEST_DIR"), "/../target/lockstep/roots");
        let mut entries: Vec<_> = std::fs::read_dir(dir).ok()?.filter_map(Result::ok).collect();
        entries.sort_by_key(|e| e.file_name());
        let p = entries.into_iter().find(|e| e.path().extension().is_some_and(|x| x == "json"))?.path();
        let state: Value = serde_json::from_slice(&std::fs::read(p).ok()?).ok()?;
        Some(json!({"state": state, "actions": [{"kind": "EndTurn"}]}))
    }

    /// 不给三个可选字段时，与 `sts2 step` 的输出逐项相同。
    #[test]
    fn without_context_matches_step() {
        let Some(req) = root_request() else { return };
        let bytes = serde_json::to_vec(&req).unwrap();
        let a = serde_json::to_value(sts2_combat_rs::step_oracle_json(&bytes)).unwrap();
        let (b, ctx, st) = step_host(&bytes);
        assert!(ctx.act_index.is_none() && st.is_some());
        assert_eq!(a, serde_json::to_value(b).unwrap());
    }

    /// 给了字段就真的写进 static_ctx（导入后默认是 0）。
    #[test]
    fn context_is_written() {
        let Some(mut req) = root_request() else { return };
        req["actions"] = json!([]);
        req["actIndex"] = json!(2);
        req["mapCol"] = json!(3);
        req["mapRow"] = json!(5);
        let (resp, _, st) = step_host(&serde_json::to_vec(&req).unwrap());
        assert_eq!(resp.outcome, "Ok");
        let st = st.unwrap();
        assert_eq!((st.static_ctx.act_index, st.static_ctx.map_col, st.static_ctx.map_row), (2, 3, 5));
        let costs = derived_costs(&st);
        assert_eq!(costs["hand"].as_array().unwrap().len(), st.player.hand.len());
    }

    #[test]
    fn bad_json_is_error() {
        let (resp, _, st) = step_host(b"{");
        assert_eq!(resp.error_code.as_deref(), Some("InvalidRequestJson"));
        assert!(st.is_none());
    }
}
