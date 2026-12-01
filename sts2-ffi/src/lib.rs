pub mod host_wire;
pub mod import_check;
pub mod resident;
pub mod route_trace;

use host_wire::{HostProgressDto, solve_in_combat_host_v1_json};
use serde::{Deserialize, Serialize};
use smallvec::SmallVec;
use std::ffi::c_void;
use std::panic::{AssertUnwindSafe, catch_unwind};
use std::slice;
use std::sync::Arc;
use std::sync::atomic::{AtomicBool, Ordering};
use sts2_content::Sts2Content;
use sts2_kernel::hooks;
use sts2_kernel::snapshot::{
    LiveStateJson, OracleRngStreamsDto, export_live_state, export_rng_streams, import_live_state,
};
use sts2_kernel::{
    BattleState, CardHandle, ChoiceRequest, CombatEngine, CombatTerminalSummary, CreatureHandle,
    KernelError, KernelErrorKind, StepOutcome, build_terminal_summary_from_import,
};
pub use import_check::{ImportWarningDto, UnknownIdDto, check_import_pools};
use sts2_search::{InCombatSolveRequest, InCombatSolveResponse, SearchEngine, SearchProgress};
use sts2_types::Dec;

pub const ABI_VERSION: u32 = 1;

#[derive(Clone, Debug, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct CapabilitiesJson {
    pub abi_version: u32,
    /// 常驻句柄入口（`resident` 模块）的版本；新增字段，旧宿主忽略。
    pub resident_abi_version: u32,
    pub engine_id: &'static str,
    pub supported_game_version: &'static str,
    pub starter_characters: Vec<&'static str>,
}

#[derive(Clone, Debug, Serialize, Deserialize)]
#[serde(tag = "kind")]
pub enum OracleActionJson {
    StartCombat,
    #[serde(rename_all = "camelCase")]
    PlayCard {
        card_handle: i32,
        #[serde(default)]
        target_handle: Option<i32>,
        #[serde(default)]
        choices: Option<Vec<Vec<usize>>>,
    },
    #[serde(rename_all = "camelCase")]
    UsePotion {
        potion_slot: usize,
        #[serde(default)]
        target_handle: Option<i32>,
        #[serde(default)]
        choices: Option<Vec<Vec<usize>>>,
    },
    EndTurn {
        #[serde(default)]
        choices: Option<Vec<Vec<usize>>>,
    },
    #[serde(rename_all = "camelCase")]
    ResumeChoice {
        selected_indices: Vec<usize>,
    },
}

#[derive(Clone, Debug, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct OracleStepRequest {
    pub state: LiveStateJson,
    pub actions: Vec<OracleActionJson>,
}

#[derive(Clone, Debug, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct OracleStepResponse {
    pub abi_version: u32,
    pub outcome: String,
    pub won: Option<bool>,
    pub state: Option<LiveStateJson>,
    pub rng_streams: Option<OracleRngStreamsDto>,
    pub pending_choice: Option<ChoiceRequest>,
    pub error_code: Option<String>,
    pub error: Option<String>,
    /// 终局摘要：只在 `outcome = "CombatEnded"` 时给出（新增的可选字段，见 `sts2_kernel::terminal_summary`）。
    /// 「开战」口径是这次请求导入的状态（导入时记下的基线）。
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub terminal_summary: Option<CombatTerminalSummary>,
    /// `errorCode = "UnknownId"` 时：导入遇到的不认识的 ID。
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub unknown_id: Option<UnknownIdDto>,
    /// 导入时的池核对告警（不影响执行，见 `import_check`）。
    #[serde(default, skip_serializing_if = "Vec::is_empty")]
    pub import_warnings: Vec<ImportWarningDto>,
}

impl OracleStepResponse {
    /// 成功执行后的响应骨架（新增可选字段为空）。
    pub fn ok(outcome: &str, won: Option<bool>, state: LiveStateJson, rng_streams: OracleRngStreamsDto) -> Self {
        OracleStepResponse {
            abi_version: ABI_VERSION,
            outcome: outcome.to_owned(),
            won,
            state: Some(state),
            rng_streams: Some(rng_streams),
            pending_choice: None,
            error_code: None,
            error: None,
            terminal_summary: None,
            unknown_id: None,
            import_warnings: Vec::new(),
        }
    }
}

pub fn error_response(code: &str, msg: String) -> OracleStepResponse {
    OracleStepResponse {
        abi_version: ABI_VERSION,
        outcome: if code == "Unsupported" || code == "UnknownId" {
            "Unsupported".to_owned()
        } else {
            "Error".to_owned()
        },
        won: None,
        state: None,
        rng_streams: None,
        pending_choice: None,
        error_code: Some(code.to_owned()),
        error: Some(msg),
        terminal_summary: None,
        unknown_id: None,
        import_warnings: Vec::new(),
    }
}

/// 导入失败时的响应。导入阶段的 `Unsupported { kind, id }` 都是「不认识的 ID」（见 `import_live_state` 的说明）：
/// `outcome = "Unsupported"`、`errorCode = "UnknownId"`、`unknownId = {kind, id}`；其它导入错误 → `SnapshotImport`。
pub fn import_error_response(e: &KernelError) -> OracleStepResponse {
    match e.kind() {
        KernelErrorKind::Unsupported { kind, id } => {
            let mut r = error_response("UnknownId", format!("unsupported {kind}: {id}"));
            r.unknown_id = Some(UnknownIdDto { kind: (*kind).to_owned(), id: id.clone() });
            r
        }
        _ => error_response("SnapshotImport", e.to_string()),
    }
}

/// 导入失败映射成 `(outcome, errorCode, error)`，给没有 `unknownId` 字段的求解类响应用。
pub fn import_error_codes(e: &KernelError) -> (&'static str, &'static str, String) {
    match e.kind() {
        KernelErrorKind::Unsupported { kind, id } => ("Unsupported", "UnknownId", format!("unsupported {kind}: {id}")),
        _ => ("Error", "SnapshotImport", e.to_string()),
    }
}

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

fn kernel_error_response(e: &KernelError, generic_code: &str) -> OracleStepResponse {
    match e.kind() {
        KernelErrorKind::Unsupported { kind, id } => {
            error_response("Unsupported", format!("unsupported {kind}: {id}"))
        }
        _ => error_response(generic_code, e.to_string()),
    }
}

/// 执行一个单步动作（`sts2_rs_step_oracle` 与常驻句柄的终局回放共用）。
pub(crate) fn apply_oracle_action(
    state: &mut BattleState,
    content: &Sts2Content,
    action: OracleActionJson,
) -> Result<StepOutcome, KernelError> {
    match action {
        OracleActionJson::StartCombat => CombatEngine::start_combat(state, content),
        OracleActionJson::PlayCard {
            card_handle,
            target_handle,
            choices,
        } => run_action_with_choices(state, content, choices, |s, q| {
            CombatEngine::play_card(
                s,
                content,
                CardHandle(card_handle as u32),
                target_handle.map(|h| CreatureHandle(h as u32)),
                q,
            )
        }),
        OracleActionJson::UsePotion {
            potion_slot,
            target_handle,
            choices,
        } => run_action_with_choices(state, content, choices, |s, q| {
            CombatEngine::use_potion(
                s,
                content,
                potion_slot,
                target_handle.map(|h| CreatureHandle(h as u32)),
                q,
            )
        }),
        OracleActionJson::EndTurn { choices } => {
            run_action_with_choices(state, content, choices, |s, _q| {
                CombatEngine::end_player_turn(s, content)
            })
        }
        OracleActionJson::ResumeChoice { selected_indices } => {
            CombatEngine::resume_choice(state, content, &selected_indices)
        }
    }
}

/// 把当前状态导出成 `sts2_rs_step_oracle` 的响应（完整状态、随机数流、有效能量上限）。
pub(crate) fn export_oracle_response(
    state: &mut BattleState,
    content: &Sts2Content,
    last_outcome: StepOutcome,
) -> OracleStepResponse {
    let mut exported = match export_live_state(state) {
        Ok(s) => s,
        Err(e) => return error_response("ExportError", e.to_string()),
    };
    let base_max = Dec::from_i32(state.player.max_energy);
    if let Ok(eff) = hooks::modify_max_energy(state, content, base_max) {
        if let Ok(eff_i32) = eff.to_i32_trunc() {
            exported.player.effective_max_energy = Some(eff_i32);
        }
    }
    let rng_streams = export_rng_streams(state);

    match last_outcome {
        StepOutcome::Completed => OracleStepResponse::ok("Ok", None, exported, rng_streams),
        StepOutcome::NeedsChoice(req) => {
            let mut r = OracleStepResponse::ok("NeedsChoice", None, exported, rng_streams);
            r.pending_choice = Some(*req);
            r
        }
        StepOutcome::CombatEnded { won } => {
            let mut r = OracleStepResponse::ok("CombatEnded", Some(won), exported, rng_streams);
            // 终局摘要：相对导入时记下的基线（常驻句柄的 returnFinalState 也经过这里）。
            r.terminal_summary = build_terminal_summary_from_import(state, won);
            r
        }
    }
}

pub fn step_oracle_json(req_json: &[u8]) -> OracleStepResponse {
    let req: OracleStepRequest = match serde_json::from_slice(req_json) {
        Ok(r) => r,
        Err(e) => return error_response("InvalidRequestJson", e.to_string()),
    };

    let content = Sts2Content;
    let mut state: BattleState = match import_live_state(&req.state, &content) {
        Ok(s) => s,
        Err(e) => return import_error_response(&e),
    };
    let mut import_warnings = check_import_pools(&state);
    // 战斗状态里不认识的键（只报告，不影响执行）
    if let Some(raw) = serde_json::from_slice::<serde_json::Value>(req_json).ok().and_then(|v| v.get("state").cloned()) {
        import_warnings.extend(crate::import_check::unknown_key_warnings(&crate::import_check::unknown_live_state_keys(&raw)));
    }

    let mut last_outcome = StepOutcome::Completed;
    for action in req.actions {
        match apply_oracle_action(&mut state, &content, action) {
            Ok(outcome) => {
                last_outcome = outcome;
                if matches!(
                    last_outcome,
                    StepOutcome::NeedsChoice(_) | StepOutcome::CombatEnded { .. }
                ) {
                    break;
                }
            }
            Err(e) => return kernel_error_response(&e, "ExecutionError"),
        }
    }

    let mut resp = export_oracle_response(&mut state, &content, last_outcome);
    resp.import_warnings = import_warnings;
    resp
}

/// # Safety
/// If non-null, `out_ptr` and `out_len` must be valid, properly aligned, writable pointers.
unsafe fn write_owned_bytes(bytes: Vec<u8>, out_ptr: *mut *mut u8, out_len: *mut usize) -> i32 {
    if out_ptr.is_null() || out_len.is_null() {
        return -1;
    }
    let mut boxed = bytes.into_boxed_slice();
    let len = boxed.len();
    let ptr = boxed.as_mut_ptr();
    std::mem::forget(boxed);
    unsafe {
        *out_ptr = ptr;
        *out_len = len;
    }
    0
}

#[unsafe(no_mangle)]
pub extern "C" fn sts2_rs_abi_version() -> u32 {
    catch_unwind(|| ABI_VERSION).unwrap_or(0)
}

/// # Safety
/// `out_ptr` and `out_len` must be valid writable pointers (or null, in which case `-1` is returned).
/// On success (`0`), the caller owns the returned buffer and must release it once via `sts2_rs_free_buffer`.
#[unsafe(no_mangle)]
pub unsafe extern "C" fn sts2_rs_capabilities(out_ptr: *mut *mut u8, out_len: *mut usize) -> i32 {
    let res = catch_unwind(AssertUnwindSafe(|| {
        let caps = CapabilitiesJson {
            abi_version: ABI_VERSION,
            resident_abi_version: resident::RESIDENT_ABI_VERSION,
            engine_id: "sts2-combat-rs",
            supported_game_version: "v0.114.0",
            starter_characters: vec![
                "IRONCLAD",
                "SILENT",
                "DEFECT",
                "REGENT",
                "NECROBINDER",
                "FOOL",
            ],
        };
        let bytes = serde_json::to_vec(&caps).unwrap_or_default();
        unsafe { write_owned_bytes(bytes, out_ptr, out_len) }
    }));
    res.unwrap_or(-2)
}

/// # Safety
/// `req_ptr` must be readable for `req_len` bytes, and `out_ptr`/`out_len` must be valid writable pointers.
/// On success (`0`), the caller must release the returned buffer once via `sts2_rs_free_buffer`.
#[unsafe(no_mangle)]
pub unsafe extern "C" fn sts2_rs_step_oracle(
    req_ptr: *const u8,
    req_len: usize,
    out_ptr: *mut *mut u8,
    out_len: *mut usize,
) -> i32 {
    if req_ptr.is_null() || out_ptr.is_null() || out_len.is_null() {
        return -1;
    }
    let res = catch_unwind(AssertUnwindSafe(|| {
        let req_slice = unsafe { slice::from_raw_parts(req_ptr, req_len) };
        let resp = step_oracle_json(req_slice);
        let bytes = serde_json::to_vec(&resp).unwrap_or_default();
        unsafe { write_owned_bytes(bytes, out_ptr, out_len) }
    }));
    res.unwrap_or(-2)
}

#[derive(Clone, Debug, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct SolveInCombatJsonResponse {
    pub abi_version: u32,
    pub outcome: String,
    pub solution: Option<InCombatSolveResponse>,
    pub error_code: Option<String>,
    pub error: Option<String>,
}

pub fn solve_in_combat_json(req_json: &[u8]) -> SolveInCombatJsonResponse {
    let req: InCombatSolveRequest = match serde_json::from_slice(req_json) {
        Ok(r) => r,
        Err(e) => {
            return SolveInCombatJsonResponse {
                abi_version: ABI_VERSION,
                outcome: "Error".to_owned(),
                solution: None,
                error_code: Some("InvalidRequestJson".to_owned()),
                error: Some(e.to_string()),
            };
        }
    };
    let content = Sts2Content;
    match SearchEngine.solve(&req, &content) {
        Ok(sol) => SolveInCombatJsonResponse {
            abi_version: ABI_VERSION,
            outcome: "Ok".to_owned(),
            solution: Some(sol),
            error_code: None,
            error: None,
        },
        Err(e) => match e.kind() {
            KernelErrorKind::Unsupported { kind, id } => SolveInCombatJsonResponse {
                abi_version: ABI_VERSION,
                outcome: "Unsupported".to_owned(),
                solution: None,
                // 这个入口由搜索层导入：出错时重试一次导入，导入本身就失败的是「不认识的 ID」。
                error_code: Some(
                    if req.root_state_json.as_ref().is_some_and(|j| import_live_state(j, &Sts2Content).is_err()) {
                        "UnknownId"
                    } else {
                        "Unsupported"
                    }
                    .to_owned(),
                ),
                error: Some(format!("unsupported {kind}: {id}")),
            },
            KernelErrorKind::PotionPolicyUnsatisfied(_) => SolveInCombatJsonResponse {
                abi_version: ABI_VERSION,
                outcome: "Error".to_owned(),
                solution: None,
                error_code: Some("hard_potion_policy_unsatisfied".to_owned()),
                error: Some(e.to_string()),
            },
            _ => SolveInCombatJsonResponse {
                abi_version: ABI_VERSION,
                outcome: "Error".to_owned(),
                solution: None,
                error_code: Some("SearchError".to_owned()),
                error: Some(e.to_string()),
            },
        },
    }
}

/// # Safety
/// `req_ptr` must be readable for `req_len` bytes, and `out_ptr`/`out_len` must be valid writable pointers.
/// On success (`0`), the caller must release the returned buffer once via `sts2_rs_free_buffer`.
#[unsafe(no_mangle)]
pub unsafe extern "C" fn sts2_rs_solve_in_combat(
    req_ptr: *const u8,
    req_len: usize,
    out_ptr: *mut *mut u8,
    out_len: *mut usize,
) -> i32 {
    if req_ptr.is_null() || out_ptr.is_null() || out_len.is_null() {
        return -1;
    }
    let res = catch_unwind(AssertUnwindSafe(|| {
        let req_slice = unsafe { slice::from_raw_parts(req_ptr, req_len) };
        let resp = solve_in_combat_json(req_slice);
        let bytes = serde_json::to_vec(&resp).unwrap_or_default();
        unsafe { write_owned_bytes(bytes, out_ptr, out_len) }
    }));
    res.unwrap_or(-2)
}

#[unsafe(no_mangle)]
pub extern "C" fn sts2_rs_cancel_token_create() -> *mut c_void {
    catch_unwind(|| {
        let token = Arc::new(AtomicBool::new(false));
        Arc::into_raw(token) as *mut c_void
    })
    .unwrap_or(std::ptr::null_mut())
}

/// # Safety
/// `token` must be null or a live pointer returned by `sts2_rs_cancel_token_create` that has not been freed.
#[unsafe(no_mangle)]
pub unsafe extern "C" fn sts2_rs_cancel_token_cancel(token: *mut c_void) {
    if token.is_null() {
        return;
    }
    let _ = catch_unwind(AssertUnwindSafe(|| {
        let flag = unsafe { &*(token as *const AtomicBool) };
        flag.store(true, Ordering::Release);
    }));
}

/// # Safety
/// `token` must be null or a live pointer returned by `sts2_rs_cancel_token_create` that is freed at most once.
#[unsafe(no_mangle)]
pub unsafe extern "C" fn sts2_rs_cancel_token_free(token: *mut c_void) {
    if token.is_null() {
        return;
    }
    let _ = catch_unwind(AssertUnwindSafe(|| unsafe {
        drop(Arc::from_raw(token as *const AtomicBool));
    }));
}

pub fn solve_in_combat_with_controls_json(
    req_json: &[u8],
    cancel: &AtomicBool,
    progress_cb: Option<&(dyn Fn(&SearchProgress) + Sync)>,
) -> SolveInCombatJsonResponse {
    let req: InCombatSolveRequest = match serde_json::from_slice(req_json) {
        Ok(r) => r,
        Err(e) => {
            return SolveInCombatJsonResponse {
                abi_version: ABI_VERSION,
                outcome: "Error".to_owned(),
                solution: None,
                error_code: Some("InvalidRequestJson".to_owned()),
                error: Some(e.to_string()),
            };
        }
    };
    let Some(ref live_json) = req.root_state_json else {
        return SolveInCombatJsonResponse {
            abi_version: ABI_VERSION,
            outcome: "Unsupported".to_owned(),
            solution: None,
            error_code: Some("Unsupported".to_owned()),
            error: Some("unsupported SearchEngine: missing_root_state_json".to_owned()),
        };
    };
    let content = Sts2Content;
    let state = match import_live_state(live_json, &content) {
        Ok(s) => s,
        Err(e) => {
            let (outcome, code, msg) = import_error_codes(&e);
            return SolveInCombatJsonResponse {
                abi_version: ABI_VERSION,
                outcome: outcome.to_owned(),
                solution: None,
                error_code: Some(code.to_owned()),
                error: Some(msg),
            };
        }
    };
    match SearchEngine.solve_state_with_controls(&state, &req.policy, &content, cancel, progress_cb) {
        Ok(sol) => SolveInCombatJsonResponse {
            abi_version: ABI_VERSION,
            outcome: "Ok".to_owned(),
            solution: Some(sol),
            error_code: None,
            error: None,
        },
        Err(e) => match e.kind() {
            KernelErrorKind::Unsupported { kind, id } => SolveInCombatJsonResponse {
                abi_version: ABI_VERSION,
                outcome: "Unsupported".to_owned(),
                solution: None,
                error_code: Some("Unsupported".to_owned()),
                error: Some(format!("unsupported {kind}: {id}")),
            },
            KernelErrorKind::PotionPolicyUnsatisfied(_) => SolveInCombatJsonResponse {
                abi_version: ABI_VERSION,
                outcome: "Error".to_owned(),
                solution: None,
                error_code: Some("hard_potion_policy_unsatisfied".to_owned()),
                error: Some(e.to_string()),
            },
            _ => SolveInCombatJsonResponse {
                abi_version: ABI_VERSION,
                outcome: "Error".to_owned(),
                solution: None,
                error_code: Some("SearchError".to_owned()),
                error: Some(e.to_string()),
            },
        },
    }
}

/// # Safety
/// - `req_ptr` must be readable for `req_len` bytes, and `out_ptr`/`out_len` must be valid writable pointers.
/// - `cancel_token` must be null or a live pointer created by `sts2_rs_cancel_token_create` and kept valid through return.
/// - If `progress_cb` is `Some`, it must be safe to invoke concurrently with `user_data` until this call returns.
/// - On success (`0`), the caller must release the returned buffer once via `sts2_rs_free_buffer`.
#[unsafe(no_mangle)]
pub unsafe extern "C" fn sts2_rs_solve_in_combat_with_controls(
    req_ptr: *const u8,
    req_len: usize,
    cancel_token: *const c_void,
    progress_cb: Option<extern "C" fn(*const u8, usize, *mut c_void)>,
    user_data: *mut c_void,
    out_ptr: *mut *mut u8,
    out_len: *mut usize,
) -> i32 {
    if req_ptr.is_null() || out_ptr.is_null() || out_len.is_null() {
        return -1;
    }
    let res = catch_unwind(AssertUnwindSafe(|| {
        let req_slice = unsafe { slice::from_raw_parts(req_ptr, req_len) };
        let cancel_holder: Arc<AtomicBool> = if cancel_token.is_null() {
            Arc::new(AtomicBool::new(false))
        } else {
            unsafe {
                let raw = cancel_token as *const AtomicBool;
                Arc::increment_strong_count(raw);
                Arc::from_raw(raw)
            }
        };
        let user_data_addr = user_data as usize;
        let forwarder = move |p: &SearchProgress| {
            if let Some(cb) = progress_cb {
                if let Ok(bytes) = serde_json::to_vec(p) {
                    cb(bytes.as_ptr(), bytes.len(), user_data_addr as *mut c_void);
                }
            }
        };
        let progress_ref: Option<&(dyn Fn(&SearchProgress) + Sync)> =
            progress_cb.map(|_| &forwarder as &(dyn Fn(&SearchProgress) + Sync));
        let resp = solve_in_combat_with_controls_json(req_slice, &cancel_holder, progress_ref);
        let bytes = serde_json::to_vec(&resp).unwrap_or_default();
        unsafe { write_owned_bytes(bytes, out_ptr, out_len) }
    }));
    res.unwrap_or(-2)
}

/// # Safety
/// - `req_ptr` must be readable for `req_len` bytes, and `out_ptr`/`out_len` must be valid writable pointers.
/// - `cancel_token` must be null or a live pointer created by `sts2_rs_cancel_token_create` and kept valid through return.
/// - If `progress_cb` is `Some`, it must be safe to invoke concurrently with `user_data` until this call returns.
/// - On success (`0`), the caller must release the returned buffer once via `sts2_rs_free_buffer`.
#[unsafe(no_mangle)]
pub unsafe extern "C" fn sts2_rs_solve_in_combat_host_v1(
    req_ptr: *const u8,
    req_len: usize,
    cancel_token: *const c_void,
    progress_cb: Option<extern "C" fn(*const u8, usize, *mut c_void)>,
    user_data: *mut c_void,
    out_ptr: *mut *mut u8,
    out_len: *mut usize,
) -> i32 {
    if req_ptr.is_null() || out_ptr.is_null() || out_len.is_null() {
        return -1;
    }
    let res = catch_unwind(AssertUnwindSafe(|| {
        let req_slice = unsafe { slice::from_raw_parts(req_ptr, req_len) };
        let cancel_holder: Arc<AtomicBool> = if cancel_token.is_null() {
            Arc::new(AtomicBool::new(false))
        } else {
            unsafe {
                let raw = cancel_token as *const AtomicBool;
                Arc::increment_strong_count(raw);
                Arc::from_raw(raw)
            }
        };
        let user_data_addr = user_data as usize;
        let forwarder = move |p: &HostProgressDto| {
            if let Some(cb) = progress_cb {
                if let Ok(bytes) = serde_json::to_vec(p) {
                    cb(bytes.as_ptr(), bytes.len(), user_data_addr as *mut c_void);
                }
            }
        };
        let progress_ref: Option<&(dyn Fn(&HostProgressDto) + Sync)> =
            progress_cb.map(|_| &forwarder as &(dyn Fn(&HostProgressDto) + Sync));
        let resp = solve_in_combat_host_v1_json(req_slice, &cancel_holder, progress_ref);
        let bytes = serde_json::to_vec(&resp).unwrap_or_default();
        unsafe { write_owned_bytes(bytes, out_ptr, out_len) }
    }));
    match res {
        Ok(rc) => rc,
        Err(payload) => {
            let msg = payload
                .downcast_ref::<&str>()
                .copied()
                .or_else(|| payload.downcast_ref::<String>().map(|s| s.as_str()))
                .unwrap_or("unknown panic");
            let resp = host_wire::HostSolveResponse {
                abi_version: ABI_VERSION as i32,
                outcome: "Failed".to_owned(),
                failure_code: Some("rust_kernel_panic".to_owned()),
                field_path: None,
                error: Some(format!("Rust combat kernel panicked: {msg}")),
                result: None,
                best_so_far: None,
                effective_degree_of_parallelism: 1,
                total_elapsed_milliseconds: 0.0,
            };
            match serde_json::to_vec(&resp) {
                Ok(bytes) => unsafe { write_owned_bytes(bytes, out_ptr, out_len) },
                Err(_) => -2,
            }
        }
    }
}

/// # Safety
/// `ptr` must be null or a buffer pointer previously returned by an `sts2_rs_*` export with the exact matching `len`,
/// and must be freed at most once.
#[unsafe(no_mangle)]
pub unsafe extern "C" fn sts2_rs_free_buffer(ptr: *mut u8, len: usize) {
    if ptr.is_null() {
        return;
    }
    let _ = catch_unwind(AssertUnwindSafe(|| unsafe {
        let slice = slice::from_raw_parts_mut(ptr, len);
        let _ = Box::from_raw(slice as *mut [u8]);
    }));
}
