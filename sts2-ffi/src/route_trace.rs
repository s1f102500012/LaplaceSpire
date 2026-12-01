//! 路线逐步信息（`sts2_rs_route_trace`）：一次调用把整条路线从根走一遍，返回回放真游戏时每一步需要的
//! 「内核在这一步之后的状态」与「这一步里每个选择窗口」。
//!
//! 用途：整局外壳把 Rust 路线放回真游戏逐步执行时（`tools/lockstep-host/RouteReplay.cs` 的 `RunRustRouteStep`），
//! 原来每一步都起一个 `sts2 step-host` 子进程，请求是「根 + 已走过的全部动作 + 本步」（每步从头重放，平方复杂度），
//! 有 n 个选择的动作还要先带前 0..n-1 个选择各请求一次，取每个 NeedsChoice 窗口。这里在一个状态上顺序推进，
//! 每步只在本步开始时的状态副本上做同样的几次执行，结果与那些子进程请求的响应逐项相同（`tests/route_trace.rs`
//! 用 `step_oracle_json` 逐步核对），总复杂度对路线长度是线性的。
//!
//! 请求：`{"state": LiveStateJson, "actions": [PlannedAction...], "compact"?: bool}`。`actions` 就是求解响应的 `solution.actions`
//! （或 `sts2 bench` 结果里的 `actions`）：`PlayCard` / `UsePotion` / `EndTurn`，选择内嵌在 `choices` 里。
//! `TurnSetup`（开战就停在选择上的根）与 `sts2 step-host` 一样不认识：那一步记为执行失败、停在那里。
//!
//! 响应（`traceVersion = 1`）：
//! - `outcome`：`Ok`（根导入成功；路线是否走完看 `steps`）/ `Error` / `Unsupported`（根导入失败或请求不合法，
//!   `errorCode` / `error` 同 `sts2_rs_step_oracle`）。
//! - `initial`：根导入后不执行任何动作的单步响应（= `step-host` 请求 `{state, actions: []}` 的响应）。
//! - `steps[k]`：路线第 k 个动作。
//!   - `probes[w]`（w = 0..n-1，n 为本步的选择数）：只带前 w 个选择执行本步的响应（= `step-host` 请求
//!     「根 + 前 k 个动作 + 本步去掉第 w 个起的选择」的响应），NeedsChoice 时另带 `derived.costs`（各牌堆每张牌的
//!     实际费用，格式同 `sts2 step-host`）。遇到第一个不是 NeedsChoice 的探测就停（它也放进来），本步没有 `response`。
//!   - `response`：带全部选择执行本步的响应（= `step-host` 请求「根 + 前 k 个动作 + 本步」的响应）。
//!   - 逐步推进到 `response` 是 `CombatEnded`、`NeedsChoice`、`Error` / `Unsupported` 或某个探测不是 NeedsChoice
//!     为止；之后的动作不再执行。
//! - 每个响应都是 `sts2_rs_step_oracle` 的响应格式（`OracleStepResponse`）；`CombatEnded` 时带终局摘要，
//!   「开战」口径是根（与每步从根重放的 `step-host` 相同）。
//!
//! - `compact: true` 时每个响应按 [`compact_response`] 瘦身（体积约降一半以上，回放用到的键都保留）。
//!
//! 只读，不用求解资源，不碰常驻句柄。

use crate::{OracleActionJson, apply_oracle_action, check_import_pools, error_response, export_oracle_response, import_error_response};
use serde::Deserialize;
use serde_json::{Value, json};
use std::panic::{AssertUnwindSafe, catch_unwind};
use std::slice;
use std::time::Instant;
use sts2_content::Sts2Content;
use sts2_kernel::snapshot::{LiveStateJson, import_live_state};
use sts2_kernel::{BattleState, CardHandle, CardTempFlags, KernelErrorKind, StepOutcome, ordering};

/// 响应格式的版本；改响应形状就升它。
pub const ROUTE_TRACE_VERSION: u32 = 1;

#[derive(Deserialize)]
#[serde(rename_all = "camelCase", deny_unknown_fields)]
struct RouteTraceRequest {
    state: LiveStateJson,
    #[serde(default)]
    actions: Vec<Value>,
    /// 为真时每个响应按 [`compact_response`] 瘦身（回放只需要牌堆、牌、生物、药水栏、待决选择与终局摘要）。
    #[serde(default)]
    compact: bool,
}

/// 回放用不到、又占篇幅的状态键（解锁池、其它角色牌、塔罗池、可用药水池、伤害历史）。
const COMPACT_DROP_STATE_KEYS: &[&str] = &[
    "unlockedCharacterCards",
    "unlockedColorlessCards",
    "unlockedCurseCards",
    "otherCharacterCards",
    "tarotCards",
    "unlockedPotions",
    "damageHistory",
];

/// 瘦身一个单步响应（就地）：去掉顶层 `rngStreams`；`state` 去掉 [`COMPACT_DROP_STATE_KEYS`]，`cards` 只留在五个战斗牌堆
/// （手牌 / 抽牌堆 / 弃牌堆 / 消耗堆 / 打出区）里的牌与待决选择的候选牌（牌组版本的副本、已移出战斗的牌不留）。
/// 其余字段（`outcome`、`pendingChoice`、`terminalSummary`、`derived`、错误）原样保留。
/// 回放工具读的键（`RouteReplay.cs` 的 `MapRouteAction` / `IndexRustCards` / `JsonPlayIdentity`）都在保留之列。
pub fn compact_response(resp: &mut Value) {
    let candidates: Vec<i64> = resp
        .pointer("/pendingChoice/candidates")
        .and_then(Value::as_array)
        .map(|a| a.iter().filter_map(Value::as_i64).collect())
        .unwrap_or_default();
    let Some(o) = resp.as_object_mut() else { return };
    o.remove("rngStreams");
    let Some(Value::Object(st)) = o.get_mut("state") else { return };
    for k in COMPACT_DROP_STATE_KEYS {
        st.remove(*k);
    }
    let mut keep: std::collections::HashSet<i64> = candidates.into_iter().collect();
    if let Some(Value::Object(p)) = st.get("player") {
        for pile in ["handHandles", "drawHandles", "discardHandles", "exhaustHandles", "playHandles"] {
            if let Some(Value::Array(hs)) = p.get(pile) {
                keep.extend(hs.iter().filter_map(Value::as_i64));
            }
        }
    }
    if let Some(Value::Array(cards)) = st.get_mut("cards") {
        cards.retain(|c| c.get("handle").and_then(Value::as_i64).is_some_and(|h| keep.contains(&h)));
    }
}

/// 各牌堆每张牌的实际费用（与 `sts2-cli/src/step_host.rs` 的 `derived_costs` 相同；`sts2-cli` 依赖本包，
/// 方向不对不能反过来用，故照抄）。在副本上算，不影响传入的状态。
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

/// 本步去掉第 `keep` 个起的选择（`keep = 0` 时去掉 `choices` 键，同 `RunRustRouteStep`）。
fn with_choices_prefix(act: &Value, keep: usize) -> Value {
    let mut a = act.clone();
    if let Some(o) = a.as_object_mut() {
        if keep == 0 {
            o.remove("choices");
        } else if let Some(Value::Array(cs)) = o.get("choices").cloned() {
            o.insert("choices".to_owned(), Value::Array(cs.into_iter().take(keep).collect()));
        }
    }
    a
}

/// 在 `state` 的副本上执行一个动作（JSON 形式），返回（单步响应 JSON，执行后的状态）。
/// 与 `step-host` 处理「前缀之后的最后一个动作」相同：动作 JSON 解析失败 → `Error/InvalidRequestJson`；
/// 执行报错 → `Unsupported` / `ExecutionError`，没有状态。导出在状态的副本上做，返回的状态没被导出动过。
fn run_one(state: &BattleState, content: &Sts2Content, act: &Value) -> (Value, Option<BattleState>, Option<StepOutcome>) {
    let action: OracleActionJson = match serde_json::from_value(act.clone()) {
        Ok(a) => a,
        Err(e) => return (to_value(error_response("InvalidRequestJson", e.to_string())), None, None),
    };
    let mut s = state.clone();
    match apply_oracle_action(&mut s, content, action) {
        Ok(outcome) => {
            let mut exp = s.clone();
            let resp = export_oracle_response(&mut exp, content, outcome.clone());
            (to_value(resp), Some(s), Some(outcome))
        }
        Err(e) => {
            let resp = match e.kind() {
                KernelErrorKind::Unsupported { kind, id } => error_response("Unsupported", format!("unsupported {kind}: {id}")),
                _ => error_response("ExecutionError", e.to_string()),
            };
            (to_value(resp), None, None)
        }
    }
}

fn to_value<T: serde::Serialize>(v: T) -> Value {
    serde_json::to_value(v).unwrap_or(Value::Null)
}

/// 走整条路线（见模块注释）。永远返回一个响应 JSON。
pub fn route_trace_json(req_json: &[u8]) -> Value {
    let started = Instant::now();
    let fail = |code: &str, msg: String| {
        let mut v = to_value(error_response(code, msg));
        if let Some(o) = v.as_object_mut() {
            o.insert("traceVersion".to_owned(), json!(ROUTE_TRACE_VERSION));
            o.insert("steps".to_owned(), json!([]));
            o.insert("elapsedMs".to_owned(), json!(started.elapsed().as_secs_f64() * 1000.0));
        }
        v
    };
    let req: RouteTraceRequest = match serde_json::from_slice(req_json) {
        Ok(r) => r,
        Err(e) => return fail("InvalidRequestJson", e.to_string()),
    };
    let content = Sts2Content;
    let mut state: BattleState = match import_live_state(&req.state, &content) {
        Ok(s) => s,
        Err(e) => {
            let mut v = to_value(import_error_response(&e));
            if let Some(o) = v.as_object_mut() {
                o.insert("traceVersion".to_owned(), json!(ROUTE_TRACE_VERSION));
                o.insert("steps".to_owned(), json!([]));
                o.insert("elapsedMs".to_owned(), json!(started.elapsed().as_secs_f64() * 1000.0));
            }
            return v;
        }
    };
    let import_warnings = check_import_pools(&state);
    let initial = {
        let mut exp = state.clone();
        let mut r = export_oracle_response(&mut exp, &content, StepOutcome::Completed);
        r.import_warnings = import_warnings;
        to_value(r)
    };

    let compact = req.compact;
    let finish = |mut v: Value| {
        if compact {
            compact_response(&mut v);
        }
        v
    };
    let initial = finish(initial);
    let mut steps: Vec<Value> = Vec::with_capacity(req.actions.len());
    'route: for (k, act) in req.actions.iter().enumerate() {
        let n = act.get("choices").and_then(Value::as_array).map_or(0, Vec::len);
        let mut probes: Vec<Value> = Vec::new();
        for w in 0..n {
            let (mut resp, after, _) = run_one(&state, &content, &with_choices_prefix(act, w));
            let needs = resp.get("outcome").and_then(Value::as_str) == Some("NeedsChoice");
            if needs {
                if let (Some(st), Some(o)) = (after.as_ref(), resp.as_object_mut()) {
                    o.insert("derived".to_owned(), json!({ "costs": derived_costs(st) }));
                }
            }
            probes.push(finish(resp));
            if !needs {
                steps.push(json!({ "index": k, "probes": probes, "response": Value::Null }));
                break 'route;
            }
        }
        let (resp, after, outcome) = run_one(&state, &content, act);
        steps.push(json!({ "index": k, "probes": probes, "response": finish(resp) }));
        match (after, outcome) {
            (Some(next), Some(StepOutcome::Completed)) => state = next,
            _ => break 'route, // CombatEnded / NeedsChoice / 执行失败：之后的动作不再执行
        }
    }

    json!({
        "abiVersion": crate::ABI_VERSION,
        "traceVersion": ROUTE_TRACE_VERSION,
        "outcome": "Ok",
        "errorCode": Value::Null,
        "error": Value::Null,
        "initial": initial,
        "actions": req.actions.len(),
        "steps": steps,
        "elapsedMs": started.elapsed().as_secs_f64() * 1000.0,
    })
}

#[unsafe(no_mangle)]
pub extern "C" fn sts2_rs_route_trace_version() -> u32 {
    catch_unwind(|| ROUTE_TRACE_VERSION).unwrap_or(0)
}

/// 走整条路线并返回逐步信息（见模块注释）。返回 0 时 `*out_ptr/*out_len` 是响应 JSON，调用方用
/// `sts2_rs_free_buffer` 恰好释放一次。-1 = 指针参数为空；-2 = 内部 panic 或写不出响应。
///
/// # Safety
/// `req_ptr` 可读 `req_len` 字节；`out_ptr` / `out_len` 是有效的可写指针。
#[unsafe(no_mangle)]
pub unsafe extern "C" fn sts2_rs_route_trace(
    req_ptr: *const u8,
    req_len: usize,
    out_ptr: *mut *mut u8,
    out_len: *mut usize,
) -> i32 {
    if req_ptr.is_null() || out_ptr.is_null() || out_len.is_null() {
        return -1;
    }
    let res = catch_unwind(AssertUnwindSafe(|| {
        let req = unsafe { slice::from_raw_parts(req_ptr, req_len) };
        serde_json::to_vec(&route_trace_json(req)).ok()
    }));
    match res {
        Ok(Some(bytes)) => unsafe { crate::write_owned_bytes(bytes, out_ptr, out_len) },
        _ => -2,
    }
}
