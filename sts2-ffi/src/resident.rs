//! 常驻句柄入口：外壳进程建一次句柄，之后在同一个句柄上连续求解成千上万场，复用资源池与线程池。
//!
//! 约定（函数签名、字段、终止状态、线程与内存约定）见 `docs/FFI-RESIDENT-HANDLE-2026-12-01.md`。
//! 这里的请求 / 响应类型只服务新入口；策略直接用 `sts2_search::SearchPolicy`（通用入口与
//! `tools/policy-lab/policies/*.json` 用的同一个 DTO），不碰 `host_wire.rs` 的宿主策略 DTO。

use crate::{OracleActionJson, OracleStepResponse, apply_oracle_action, export_oracle_response};
use serde::{Deserialize, Serialize};
use serde_json::Value;
use std::collections::HashMap;
use std::panic::{AssertUnwindSafe, catch_unwind};
use std::slice;
use std::sync::atomic::{AtomicBool, AtomicU64, Ordering};
use std::sync::{Arc, LazyLock};
use std::time::Instant;
use sts2_content::Sts2Content;
use sts2_kernel::snapshot::{LiveStateJson, import_live_state};
use sts2_kernel::{BattleState, KernelError, KernelErrorKind, StepOutcome};
use sts2_search::{
    InCombatSolveResponse, PlannedAction, SearchEngine, SearchPolicy, SearchProgress,
    SolverResources, with_solver_resources,
};

/// 常驻句柄这组入口自己的版本号。与 `ABI_VERSION` 分开：`ABI_VERSION` 被游戏内 C# 宿主逐字比对
/// （`sts2_rs_abi_version()`、能力 JSON、宿主响应三处都要等于 1），升它会让已有宿主拒绝加载，
/// 而这次只是新增导出函数、已有入口的请求与响应不变（能力 JSON 只多一个字段）。
pub const RESIDENT_ABI_VERSION: u32 = 1;

/// 束宽组合并行度上限（与 `sts2_search::eval::weights::MAXIMUM_SEARCH_MAX_DEGREE_OF_PARALLELISM` 相同）。
const MAX_DOP: usize = 16;

// ---------------------------------------------------------------------------------------------
// 请求 / 响应
// ---------------------------------------------------------------------------------------------

/// 建句柄时的可选配置（`sts2_rs_resident_create` 的 JSON；给空指针或长度 0 用缺省）。
#[derive(Clone, Debug, Serialize, Deserialize)]
#[serde(rename_all = "camelCase", deny_unknown_fields)]
pub struct ResidentHandleConfig {
    /// 求解结束后最多留几套搜索资源等下次复用。缺省 1（并行度 1 的顺序求解只用 1 套）；0 = 不留。
    #[serde(default = "default_max_pooled")]
    pub max_pooled_resource_sets: usize,
    /// 某次求解展开的节点数超过这个数时，求解结束后自动 `trim`（释放留着的资源）。
    /// 用来给常驻内存封顶：资源块的大小随单次求解的节点数增长、之后不缩。缺省不设。
    #[serde(default)]
    pub retain_node_limit: Option<usize>,
}

fn default_max_pooled() -> usize {
    1
}

impl Default for ResidentHandleConfig {
    fn default() -> Self {
        Self {
            max_pooled_resource_sets: default_max_pooled(),
            retain_node_limit: None,
        }
    }
}

/// `sts2_rs_resident_solve` 的请求。
#[derive(Clone, Debug, Deserialize)]
#[serde(rename_all = "camelCase", deny_unknown_fields)]
pub struct ResidentSolveRequest {
    /// 原样带回响应，方便外壳对账。
    #[serde(default)]
    pub request_id: Option<String>,
    /// 根状态，与宿主请求的 `liveState` 同一格式（`actIndex` / `mapCol` / `mapRow` 写在这里面）。
    pub live_state: LiveStateJson,
    /// 对基准策略（`SearchPolicy::default()`，但 `timeBudgetMs = 0`）的部分覆盖，格式同
    /// `tools/policy-lab/policies/*.json` 与 `sts2 bench --policy`：对象逐键递归合并、其它值整体替换、
    /// 不认识的键报错。不给就是基准策略。
    #[serde(default)]
    pub policy: Option<Value>,
    /// 节点上限；给了就覆盖策略里的 `maxNodes`。
    #[serde(default)]
    pub max_nodes: Option<usize>,
    /// 时间预算（毫秒），0 = 不限时；给了就覆盖策略里的 `timeBudgetMs`。基准是 0。
    #[serde(default)]
    pub time_budget_ms: Option<u64>,
    /// 单场搜索的并行度；不给时取策略里的值，策略里也没写就是 1。
    #[serde(default)]
    pub max_degree_of_parallelism: Option<usize>,
    /// 为真时把求出的路线用单步执行（与 `sts2_rs_step_oracle` 相同的代码）从根走一遍，
    /// 响应带终局完整状态与随机数流（格式就是 `sts2_rs_step_oracle` 的响应）。
    #[serde(default)]
    pub return_final_state: bool,
    /// 预留：返回 K 条分组后的路线（`docs/LAPLACE-INTERFACE-DECISIONS-2026-12-01.md` 第 4 节）。
    /// **未实现**：大于 1 时照常只返回最优一条，响应的 `routeAlternatives` 写明未实现。
    #[serde(default)]
    pub route_alternatives: Option<u32>,
    /// 为真时响应带「胜利终局池」：这次搜索里见过的已获胜终局，按资源向量去掉被支配的，按本次请求的定价算目标值、
    /// 从高到低留前 `victoryPoolLimit` 条（见 `docs/FFI-RESIDENT-HANDLE-2026-12-01.md`）。只读诊断，不改变主结果。
    /// 只在并行度 1 时收集（收集挂在调用线程上）；并行度大于 1 时池为空并写明。
    #[serde(default)]
    pub return_victory_pool: bool,
    /// 胜利终局池最多返回几条（缺省 32，夹在 1..=256）。
    #[serde(default)]
    pub victory_pool_limit: Option<usize>,
    /// 严格模式（缺省关）：战斗状态 `liveState` 里出现任何不认识的键（白名单之外）都返回 `InvalidRequest`
    /// （`errorCode = "unknown_key"`，错误信息写出路径与键名）。请求顶层、`policy`、`policy.pricing` 的不认识的键
    /// 不论这个开关都报错（顶层 `deny_unknown_fields`、策略按序列化后的键校验）。关着时不认识的键只进 `importWarnings`。
    #[serde(default)]
    pub strict: bool,
    /// 测试用：在搜索的第一个进度回调里 panic，用来验证 panic 不越过 FFI 边界、句柄之后照常可用。
    #[serde(default)]
    pub debug_inject_panic: bool,
}

/// 结构化终止状态。判定条件见文档第 4 节。
#[derive(Clone, Copy, Debug, PartialEq, Eq, Serialize, Deserialize)]
pub enum ResidentStatus {
    /// 搜索按节点上限（或自然结束）停下，返回的路线打赢了。
    Won,
    /// 搜索按节点上限（或自然结束）停下，返回的路线没打赢（玩家死亡，或到回合上限仍未结束）。
    Lost,
    /// 给了时间预算且搜索因为到时而停下。仍返回当时最好的路线，`won` 是那条路线的胜负。
    Timeout,
    /// 导入或搜索时遇到内核不认识 / 明确不支持的内容（未知牌、遗物、能力、遭遇……）。
    Unsupported,
    /// 请求本身不合法：JSON 解析失败、不认识的键、策略或预算不合法、句柄无效或正被占用。
    InvalidRequest,
    /// 内核内部错误：panic、搜索报错、路线回放失败或与搜索声称不一致。
    InternalError,
}

#[derive(Clone, Debug, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct EffectiveBudget {
    pub max_nodes: usize,
    pub time_budget_ms: u64,
    pub max_degree_of_parallelism: usize,
}

/// 终局回放与搜索声称的核对（口径同 `sts2-cli/src/outcome.rs` 的 `evaluate`）。
#[derive(Clone, Debug, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct FinalStateCheck {
    /// 回放走完全部动作、胜负一致、赢的路线累计掉血也一致。
    pub consistent: bool,
    pub replay_won: bool,
    /// 回放后的累计掉血（`cumulativeHpLost` 之差）。
    pub replay_hp_lost: i32,
    /// 回放后的玩家生命。
    pub final_hp: i32,
    pub claimed_won: bool,
    pub claimed_hp_lost: i32,
    pub issues: Vec<String>,
}

#[derive(Clone, Debug, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct RouteAlternativesNote {
    pub requested: u32,
    pub implemented: bool,
    pub returned: u32,
    pub note: String,
}

/// `sts2_rs_resident_solve` 的响应。
#[derive(Clone, Debug, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct ResidentSolveResponse {
    pub resident_abi_version: u32,
    pub request_id: Option<String>,
    pub status: ResidentStatus,
    pub error_code: Option<String>,
    pub error: Option<String>,
    /// 返回路线的胜负（有路线时）。
    pub won: Option<bool>,
    /// 返回路线的累计掉血（有路线时，同 `solution.stats.hpLost`）。
    pub hp_lost: Option<i32>,
    pub effective_budget: Option<EffectiveBudget>,
    /// 搜索结果（动作序列、分数、节点数、统计），与通用入口的 `solution` 同一格式。
    pub solution: Option<InCombatSolveResponse>,
    /// `returnFinalState` 为真时：终局完整状态与随机数流（`sts2_rs_step_oracle` 的响应格式）。
    pub final_state: Option<OracleStepResponse>,
    pub final_state_check: Option<FinalStateCheck>,
    /// 请求了 `routeAlternatives > 1` 时写明未实现。
    pub route_alternatives: Option<RouteAlternativesNote>,
    /// `returnVictoryPool` 为真时：胜利终局池（新增的可选字段）。
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub victory_pool: Option<VictoryPoolOut>,
    /// 导入告警：战斗状态里不认识的键（`kind = "unknownKey"`）。没有时不出现（新增的可选字段）。
    #[serde(default, skip_serializing_if = "Vec::is_empty")]
    pub import_warnings: Vec<crate::import_check::ImportWarningDto>,
    /// 这次调用在 Rust 侧的总耗时（毫秒，含 JSON 解析、导入、搜索、回放）。计时字段，不参与确定性比较。
    pub elapsed_ms: f64,
}

impl ResidentSolveResponse {
    fn failure(
        request_id: Option<String>,
        status: ResidentStatus,
        code: &str,
        msg: impl Into<String>,
        started: Instant,
    ) -> Self {
        Self {
            resident_abi_version: RESIDENT_ABI_VERSION,
            request_id,
            status,
            error_code: Some(code.to_owned()),
            error: Some(msg.into()),
            won: None,
            hp_lost: None,
            effective_budget: None,
            solution: None,
            final_state: None,
            final_state_check: None,
            route_alternatives: None,
            victory_pool: None,
            import_warnings: Vec::new(),
            elapsed_ms: started.elapsed().as_secs_f64() * 1000.0,
        }
    }
}

/// `sts2_rs_resident_info` 的响应。
#[derive(Clone, Debug, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct ResidentHandleInfo {
    pub resident_abi_version: u32,
    pub handle: u64,
    pub config: ResidentHandleConfig,
    pub solves: u64,
    pub panics: u64,
    pub trims: u64,
    pub auto_trims: u64,
    pub pooled_resource_sets: usize,
    pub thread_pools_built: usize,
    pub busy: bool,
}

// ---------------------------------------------------------------------------------------------
// 句柄
// ---------------------------------------------------------------------------------------------

struct ResidentHandle {
    resources: Arc<SolverResources>,
    retain_node_limit: Option<usize>,
    /// 同一句柄同一时刻只允许一个求解；第二个调用拿不到就返回 `handle_busy`，不排队、不重入。
    busy: parking_lot::Mutex<()>,
    solves: AtomicU64,
    panics: AtomicU64,
    trims: AtomicU64,
    auto_trims: AtomicU64,
}

/// 句柄表：外壳拿到的是一个非零整数，不是指针。销毁后再用会得到「句柄无效」而不是野指针；
/// 一个句柄正在别的线程上求解时销毁它，求解照常做完，资源在那之后释放。
static HANDLES: LazyLock<parking_lot::Mutex<HashMap<u64, Arc<ResidentHandle>>>> =
    LazyLock::new(|| parking_lot::Mutex::new(HashMap::new()));
static NEXT_HANDLE: AtomicU64 = AtomicU64::new(1);

fn lookup(handle: u64) -> Option<Arc<ResidentHandle>> {
    HANDLES.lock().get(&handle).cloned()
}

/// 建一个句柄；配置 JSON 不合法时返回 `Err`。
pub fn resident_create(config_json: Option<&[u8]>) -> Result<u64, String> {
    let config: ResidentHandleConfig = match config_json {
        None => ResidentHandleConfig::default(),
        Some(b) if b.is_empty() => ResidentHandleConfig::default(),
        Some(b) => serde_json::from_slice(b).map_err(|e| format!("invalid handle config: {e}"))?,
    };
    let handle = ResidentHandle {
        resources: Arc::new(SolverResources::new(config.max_pooled_resource_sets)),
        retain_node_limit: config.retain_node_limit,
        busy: parking_lot::Mutex::new(()),
        solves: AtomicU64::new(0),
        panics: AtomicU64::new(0),
        trims: AtomicU64::new(0),
        auto_trims: AtomicU64::new(0),
    };
    let id = NEXT_HANDLE.fetch_add(1, Ordering::Relaxed);
    HANDLES.lock().insert(id, Arc::new(handle));
    Ok(id)
}

/// 销毁句柄。返回是否存在。
pub fn resident_destroy(handle: u64) -> bool {
    let removed = HANDLES.lock().remove(&handle);
    removed.is_some()
}

/// 释放句柄留着的资源，回到刚建时的大小。返回释放了几套；句柄无效时 `None`。
pub fn resident_trim(handle: u64) -> Option<usize> {
    let h = lookup(handle)?;
    h.trims.fetch_add(1, Ordering::Relaxed);
    Some(h.resources.trim())
}

pub fn resident_info(handle: u64) -> Option<ResidentHandleInfo> {
    let h = lookup(handle)?;
    let busy = h.busy.try_lock().is_none();
    Some(ResidentHandleInfo {
        resident_abi_version: RESIDENT_ABI_VERSION,
        handle,
        config: ResidentHandleConfig {
            max_pooled_resource_sets: h.resources.max_pooled_sets(),
            retain_node_limit: h.retain_node_limit,
        },
        solves: h.solves.load(Ordering::Relaxed),
        panics: h.panics.load(Ordering::Relaxed),
        trims: h.trims.load(Ordering::Relaxed),
        auto_trims: h.auto_trims.load(Ordering::Relaxed),
        pooled_resource_sets: h.resources.pooled_sets(),
        thread_pools_built: h.resources.thread_pools_built(),
        busy,
    })
}

fn panic_message(payload: &(dyn std::any::Any + Send)) -> String {
    payload
        .downcast_ref::<&str>()
        .map(|s| (*s).to_owned())
        .or_else(|| payload.downcast_ref::<String>().cloned())
        .unwrap_or_else(|| "unknown panic".to_owned())
}

/// 在句柄上求解一次。永远返回一个响应（含 panic：转成 `InternalError`）。
pub fn resident_solve(handle: u64, req_json: &[u8]) -> ResidentSolveResponse {
    let started = Instant::now();
    let Some(h) = lookup(handle) else {
        return ResidentSolveResponse::failure(
            None,
            ResidentStatus::InvalidRequest,
            "invalid_handle",
            format!("unknown or destroyed resident handle {handle}"),
            started,
        );
    };
    let Some(_busy) = h.busy.try_lock() else {
        return ResidentSolveResponse::failure(
            None,
            ResidentStatus::InvalidRequest,
            "handle_busy",
            "resident handle is already solving on another thread (handles are not reentrant)",
            started,
        );
    };
    h.solves.fetch_add(1, Ordering::Relaxed);
    let outcome = catch_unwind(AssertUnwindSafe(|| {
        with_solver_resources(&h.resources, || solve_inner(req_json, started))
    }));
    match outcome {
        Ok(resp) => {
            if let (Some(limit), Some(sol)) = (h.retain_node_limit, resp.solution.as_ref()) {
                if sol.nodes_expanded > limit {
                    h.resources.trim();
                    h.auto_trims.fetch_add(1, Ordering::Relaxed);
                }
            }
            resp
        }
        Err(payload) => {
            // 借出的那套资源在展开时已被直接释放（不回池）；再把池里留着的也清掉，
            // 句柄回到刚建时的状态，之后照常可用。
            h.panics.fetch_add(1, Ordering::Relaxed);
            h.resources.trim();
            let request_id = serde_json::from_slice::<Value>(req_json)
                .ok()
                .and_then(|v| v.get("requestId").and_then(Value::as_str).map(str::to_owned));
            ResidentSolveResponse::failure(
                request_id,
                ResidentStatus::InternalError,
                "rust_kernel_panic",
                format!("Rust combat kernel panicked: {}", panic_message(payload.as_ref())),
                started,
            )
        }
    }
}

// ---------------------------------------------------------------------------------------------
// 策略合并（与 sts2-cli/src/policy.rs 的 apply_overrides 同一规则；sts2-cli 依赖 ffi 的方向不对，故照抄）
// ---------------------------------------------------------------------------------------------

const MAP_KEYS: &[&str] = &["potionHpThresholdOverrides"];

/// 顶层策略键的别名（别名，序列化名），同 `sts2-cli/src/policy.rs` 的 `KEY_ALIASES`：
/// `allowRngPotions` 是 `allowRandomCards` 名副其实的新名，序列化仍写旧名。两个同时写报错。
const KEY_ALIASES: &[(&str, &str)] = &[("allowRngPotions", "allowRandomCards")];

fn normalize_aliases(v: &Value) -> Result<Value, String> {
    let mut out = v.clone();
    if let Value::Object(o) = &mut out {
        for (old, new) in KEY_ALIASES {
            if let Some(val) = o.remove(*old) {
                if o.contains_key(*new) {
                    return Err(format!("policy keys {old} and {new} are the same key; give only one"));
                }
                o.insert((*new).to_owned(), val);
            }
        }
    }
    Ok(out)
}

fn merge(base: &mut Value, over: &Value, path: &str) -> Result<(), String> {
    match (base, over) {
        (b, o) if path.strip_prefix("policy.").is_some_and(|k| MAP_KEYS.contains(&k)) => {
            *b = o.clone();
            Ok(())
        }
        (Value::Object(b), Value::Object(o)) => {
            for (k, v) in o {
                let sub = format!("{path}.{k}");
                let Some(slot) = b.get_mut(k) else {
                    return Err(format!("unknown policy key {sub}"));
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
                    None => return Some(format!("{path}.{k} (unknown key)")),
                }
            }
            y.keys().find(|k| !x.contains_key(*k)).map(|k| format!("{path}.{k}"))
        }
        (Value::Array(x), Value::Array(y)) if x.len() == y.len() => x
            .iter()
            .zip(y)
            .enumerate()
            .find_map(|(i, (v, w))| first_diff(v, w, &format!("{path}[{i}]"))),
        _ if a == b => None,
        _ => Some(format!("{path} (given {a}, deserialized as {b})")),
    }
}

/// 基准策略（`SearchPolicy::default()`，`timeBudgetMs = 0`）+ 覆盖表。
pub fn resolve_policy(over: Option<&Value>) -> Result<SearchPolicy, String> {
    let base = SearchPolicy {
        time_budget_ms: 0,
        ..SearchPolicy::default()
    };
    let Some(over) = over else {
        return Ok(base);
    };
    if !over.is_object() {
        return Err("policy must be a JSON object".to_owned());
    }
    let over = &normalize_aliases(over)?;
    let mut merged = serde_json::to_value(base).map_err(|e| e.to_string())?;
    merge(&mut merged, over, "policy")?;
    let policy: SearchPolicy =
        serde_json::from_value(merged.clone()).map_err(|e| format!("policy: {e}"))?;
    let back = serde_json::to_value(&policy).map_err(|e| e.to_string())?;
    if let Some(d) = first_diff(&merged, &back, "policy") {
        return Err(format!("policy override did not apply as written: {d}"));
    }
    Ok(policy)
}

// ---------------------------------------------------------------------------------------------
// 求解
// ---------------------------------------------------------------------------------------------

fn solve_inner(req_json: &[u8], started: Instant) -> ResidentSolveResponse {
    use ResidentStatus as S;
    let req: ResidentSolveRequest = match serde_json::from_slice(req_json) {
        Ok(r) => r,
        Err(e) => {
            return ResidentSolveResponse::failure(
                None,
                S::InvalidRequest,
                "invalid_request_json",
                e.to_string(),
                started,
            );
        }
    };
    let rid = req.request_id.clone();
    let fail = |status, code: &str, msg: String| {
        ResidentSolveResponse::failure(rid.clone(), status, code, msg, started)
    };

    let mut policy = match resolve_policy(req.policy.as_ref()) {
        Ok(p) => p,
        Err(e) => return fail(S::InvalidRequest, "invalid_policy", e),
    };
    if let Some(n) = req.max_nodes {
        policy.max_nodes = n;
    }
    if let Some(t) = req.time_budget_ms {
        policy.time_budget_ms = t;
    }
    if let Some(d) = req.max_degree_of_parallelism {
        policy.max_degree_of_parallelism = d;
    }
    if policy.max_nodes < 1 {
        return fail(S::InvalidRequest, "invalid_budget", "maxNodes must be >= 1".to_owned());
    }
    if !(1..=MAX_DOP).contains(&policy.max_degree_of_parallelism) {
        return fail(
            S::InvalidRequest,
            "invalid_budget",
            format!("maxDegreeOfParallelism must be in 1..={MAX_DOP}"),
        );
    }
    if req.route_alternatives == Some(0) {
        return fail(
            S::InvalidRequest,
            "invalid_route_alternatives",
            "routeAlternatives must be >= 1".to_owned(),
        );
    }

    // 战斗状态里不认识的键：严格模式拒绝，否则进 importWarnings。
    let unknown_keys = serde_json::from_slice::<Value>(req_json)
        .ok()
        .and_then(|v| v.get("liveState").map(crate::import_check::unknown_live_state_keys))
        .unwrap_or_default();
    if req.strict && !unknown_keys.is_empty() {
        let list: Vec<String> = unknown_keys.iter().map(|k| format!("{}.{}", k.path, k.key)).collect();
        return fail(S::InvalidRequest, "unknown_key", format!("unknown liveState keys: {}", list.join(", ")));
    }
    let import_warnings = crate::import_check::unknown_key_warnings(&unknown_keys);

    let content = Sts2Content;
    let root = match import_live_state(&req.live_state, &content) {
        Ok(s) => s,
        Err(e) => {
            return match e.kind() {
                KernelErrorKind::Unsupported { kind, id } => {
                    fail(S::Unsupported, "unsupported", format!("unsupported {kind}: {id}"))
                }
                _ => fail(S::InvalidRequest, "snapshot_import", e.to_string()),
            };
        }
    };

    let pool_guard = req.return_victory_pool.then(PoolGuard::install);
    let cancel = AtomicBool::new(false);
    let panic_cb = |_: &SearchProgress| panic!("debugInjectPanic: injected panic inside search");
    let progress: Option<&(dyn Fn(&SearchProgress) + Sync)> =
        if req.debug_inject_panic { Some(&panic_cb) } else { None };
    let sol = match SearchEngine.solve_state_with_controls(&root, &policy, &content, &cancel, progress)
    {
        Ok(s) => s,
        Err(e) => {
            return match e.kind() {
                KernelErrorKind::Unsupported { kind, id } => {
                    fail(S::Unsupported, "unsupported", format!("unsupported {kind}: {id}"))
                }
                KernelErrorKind::PotionPolicyUnsatisfied(_) => {
                    fail(S::InvalidRequest, "hard_potion_policy_unsatisfied", e.to_string())
                }
                _ => fail(S::InternalError, "search_error", e.to_string()),
            };
        }
    };

    let victory_pool = pool_guard.map(|g| {
        let raw = g.take();
        build_victory_pool(&root, &content, &policy, raw, req.victory_pool_limit)
    });

    let timed_out = policy.time_budget_ms > 0
        && (sol.stats.termination.contains("TimeLimit")
            || sol.stats.elapsed_ms >= policy.time_budget_ms);
    let mut status = if timed_out {
        S::Timeout
    } else if sol.stats.won {
        S::Won
    } else {
        S::Lost
    };
    let mut error_code = None;
    let mut error = None;

    let (final_state, final_state_check) = if req.return_final_state {
        match replay_route(&root, &content, &sol) {
            Ok((fs, check)) => {
                if !check.consistent {
                    status = S::InternalError;
                    error_code = Some("route_replay_mismatch".to_owned());
                    error = Some(check.issues.join("; "));
                }
                (Some(fs), Some(check))
            }
            Err(e) => {
                let unsupported = matches!(e.kind(), KernelErrorKind::Unsupported { .. });
                status = if unsupported { S::Unsupported } else { S::InternalError };
                error_code = Some(if unsupported { "unsupported" } else { "route_replay_failed" }.to_owned());
                error = Some(e.to_string());
                (None, None)
            }
        }
    } else {
        (None, None)
    };

    let route_alternatives = match req.route_alternatives {
        Some(k) if k > 1 => Some(RouteAlternativesNote {
            requested: k,
            implemented: false,
            returned: 1,
            note: "routeAlternatives is reserved and not implemented yet; only the best route is returned"
                .to_owned(),
        }),
        _ => None,
    };

    ResidentSolveResponse {
        resident_abi_version: RESIDENT_ABI_VERSION,
        request_id: rid,
        status,
        error_code,
        error,
        won: Some(sol.stats.won),
        hp_lost: Some(sol.stats.hp_lost),
        effective_budget: Some(EffectiveBudget {
            max_nodes: policy.max_nodes,
            time_budget_ms: policy.time_budget_ms,
            max_degree_of_parallelism: policy.max_degree_of_parallelism,
        }),
        solution: Some(sol),
        final_state,
        final_state_check,
        route_alternatives,
        victory_pool,
        import_warnings,
        elapsed_ms: started.elapsed().as_secs_f64() * 1000.0,
    }
}

// ---------------------------------------------------------------------------------------------
// 胜利终局池
// ---------------------------------------------------------------------------------------------

/// 收集开关：建时打开 `sts2_search::victory_pool`，取走或丢弃（含 panic 展开）时关掉，不留到下一次求解。
struct PoolGuard(bool);

impl PoolGuard {
    fn install() -> Self {
        sts2_search::victory_pool::install();
        PoolGuard(true)
    }
    fn take(mut self) -> Option<(Vec<sts2_search::victory_pool::PoolEntry>, u64)> {
        self.0 = false;
        sts2_search::victory_pool::take()
    }
}

impl Drop for PoolGuard {
    fn drop(&mut self) {
        if self.0 {
            let _ = sts2_search::victory_pool::take();
        }
    }
}

const VICTORY_POOL_DEFAULT_LIMIT: usize = 32;
const VICTORY_POOL_MAX_LIMIT: usize = 256;

/// 胜利终局池里的一条。
#[derive(Clone, Debug, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct VictoryPoolEntry {
    /// 终局生命。
    pub final_hp: i32,
    /// 开战时有药的栏位里，终局已不在原栏的（喝掉、自动触发，或栏位被战斗中生成的药占了），按栏位号升序。
    pub potion_slots_used: Vec<usize>,
    /// 最大生命变化（终局 − 开战）。
    pub max_hp_delta: i32,
    /// 金币变化（终局 − 开战）。
    pub gold_delta: i32,
    /// 内核追踪的各类成长计数的增量（终局 − 开战），同 `GrowthCounters` 的键。
    pub growth_delta: sts2_kernel::state::GrowthCounters,
    /// 各跑局级随机数流的终局计数（键 = 流名，如 `Shuffle`、`CombatCardGeneration`）。
    pub run_rng_counters: std::collections::BTreeMap<String, i32>,
    /// 按本次请求的定价算出的目标值 V（centi，同 `solution.stats.solverObjectiveCenti` 的口径）。
    pub objective_centi: i64,
    /// 动作序列（与 `solution.actions` 同一格式）。
    pub actions: Vec<PlannedAction>,
}

#[derive(Clone, Debug, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct VictoryPoolOut {
    /// 搜索里见到的胜利终局次数（含重复）。
    pub victories_seen: u64,
    /// 按搜索节点的资源键（终局生命、最大生命、用掉的药栏、复活次数）去重后的条数。
    pub collected: usize,
    /// 回放确认获胜的条数。
    pub replayed_won: usize,
    /// 去掉被支配的之后的条数。
    pub non_dominated: usize,
    /// 返回的条数上限。
    pub limit: usize,
    pub entries: Vec<VictoryPoolEntry>,
    /// 说明（例如并行度大于 1 时没有收集）。
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub note: Option<String>,
}

/// 一条胜利路线终局按本场定价的 V（centi），口径同终选 `FinalPlanTracker::evaluate_raw`。
fn victory_objective_centi(
    root: &BattleState,
    end: &BattleState,
    content: &Sts2Content,
    base: &sts2_search::eval::RootEvalBaseline,
) -> i64 {
    use sts2_search::eval::{ActEndingBossPolicy, PotionUsePolicy, evaluate_fast};
    let f = evaluate_fast(end, content, base, None);
    let max_hp = if f.player_max_hp > 0 { f.player_max_hp } else { base.initial_player_max_hp.max(1) };
    let heal = ActEndingBossPolicy::ranked_post_combat_relic_heal(base.post_combat_relic_heal, true, f.player_hp, max_hp);
    let persistent = ActEndingBossPolicy::compute_net_persistent_hp_delta_centi(
        f.player_hp,
        heal,
        base.initial_player_hp,
        max_hp,
        base.initial_player_max_hp,
        f.death_save_hp_restored,
        f.strategic_hp_credit,
        base.boss_hp_relief,
        base.ignore_long_term_rewards,
        i32::from(f.feed_count) * base.feed_max_hp_per_kill,
        &base.pricing,
    )
    .saturating_add(f.pricing_residual_centi);
    let mut mask = 0u16;
    let mut raw_hp = 0i32;
    let mut count = 0i32;
    for (slot, p) in root.player.potion_slots.iter().enumerate().take(16) {
        let Some(pid) = *p else { continue };
        let bit = 1u16 << slot;
        let gone = end.player.combat_generated_potion_mask & bit != 0
            || end.player.potion_slots.get(slot).copied().flatten() != Some(pid);
        if gone && base.paid_optional_slot_mask & bit != 0 {
            mask |= bit;
            raw_hp += i32::from(base.root_slot_costs[slot].max(0));
            count += 1;
        }
    }
    let cost = PotionUsePolicy::compute_net_potion_opportunity_cost_from_raw_centi(
        base.paid_raw_cost_centi(mask, raw_hp),
        count,
        i32::from(f.alchemize_count),
        i32::from(f.empty_potion_slots),
        base,
    );
    i64::from(persistent) - i64::from(cost)
}

struct PoolCand {
    entry: VictoryPoolEntry,
    present: Vec<bool>,
}

/// a 被 b 支配：生命、最大生命、金币、每类成长、每个开战药栏「还在」都不差于 b，且至少一项更好的是 b。
fn pool_dominated(a: &PoolCand, b: &PoolCand) -> bool {
    let ga = &a.entry.growth_delta;
    let gb = &b.entry.growth_delta;
    let mut pairs = vec![
        (a.entry.final_hp, b.entry.final_hp),
        (a.entry.max_hp_delta, b.entry.max_hp_delta),
        (a.entry.gold_delta, b.entry.gold_delta),
        (ga.hand_of_greed, gb.hand_of_greed),
        (ga.the_hunt, gb.the_hunt),
        (ga.feed, gb.feed),
        (ga.royalties, gb.royalties),
        (ga.alchemize, gb.alchemize),
        (ga.genetic_algorithm, gb.genetic_algorithm),
        (ga.the_scythe, gb.the_scythe),
        (ga.goopy, gb.goopy),
        (ga.forbidden_grimoire, gb.forbidden_grimoire),
        (ga.mad_science, gb.mad_science),
    ];
    pairs.extend(a.present.iter().zip(&b.present).map(|(&x, &y)| (i32::from(x), i32::from(y))));
    pairs.iter().all(|(x, y)| x <= y) && pairs.iter().any(|(x, y)| x < y)
}

fn growth_sub(a: sts2_kernel::state::GrowthCounters, b: sts2_kernel::state::GrowthCounters) -> sts2_kernel::state::GrowthCounters {
    sts2_kernel::state::GrowthCounters {
        hand_of_greed: a.hand_of_greed - b.hand_of_greed,
        the_hunt: a.the_hunt - b.the_hunt,
        feed: a.feed - b.feed,
        royalties: a.royalties - b.royalties,
        alchemize: a.alchemize - b.alchemize,
        genetic_algorithm: a.genetic_algorithm - b.genetic_algorithm,
        the_scythe: a.the_scythe - b.the_scythe,
        goopy: a.goopy - b.goopy,
        forbidden_grimoire: a.forbidden_grimoire - b.forbidden_grimoire,
        mad_science: a.mad_science - b.mad_science,
    }
}

fn build_victory_pool(
    root: &BattleState,
    content: &Sts2Content,
    policy: &SearchPolicy,
    raw: Option<(Vec<sts2_search::victory_pool::PoolEntry>, u64)>,
    limit: Option<usize>,
) -> VictoryPoolOut {
    let limit = limit.unwrap_or(VICTORY_POOL_DEFAULT_LIMIT).clamp(1, VICTORY_POOL_MAX_LIMIT);
    let (pool, seen) = raw.unwrap_or_default();
    let note = (policy.max_degree_of_parallelism > 1).then(|| {
        "victory pool is only collected at maxDegreeOfParallelism = 1; entries may be missing".to_owned()
    });
    let base = sts2_search::eval::RootEvalBaseline::from_state_with_policy(root, content, policy);
    let collected = pool.len();
    let mut cands: Vec<PoolCand> = Vec::new();
    for e in pool {
        let mut s = root.clone();
        let mut won = false;
        'acts: for a in &e.actions {
            for step in to_oracle_actions(a) {
                match apply_oracle_action(&mut s, content, step) {
                    Ok(StepOutcome::CombatEnded { won: w }) => {
                        won = w;
                        break 'acts;
                    }
                    Ok(_) => {}
                    Err(_) => break 'acts,
                }
            }
        }
        if !won {
            continue;
        }
        let mut used = Vec::new();
        let mut present = Vec::new();
        for (slot, p) in root.player.potion_slots.iter().enumerate().take(16) {
            let Some(pid) = *p else { continue };
            let gone = s.player.combat_generated_potion_mask & (1u16 << slot) != 0
                || s.player.potion_slots.get(slot).copied().flatten() != Some(pid);
            present.push(!gone);
            if gone {
                used.push(slot);
            }
        }
        let run_rng_counters = sts2_types::RunRngType::ALL
            .iter()
            .map(|&rt| (rt.as_pascal_str().to_owned(), s.run_rngs.get(rt).counter))
            .collect();
        let entry = VictoryPoolEntry {
            final_hp: s.player.current_hp,
            potion_slots_used: used,
            max_hp_delta: s.player.max_hp - root.player.max_hp,
            gold_delta: s.player.gold - root.player.gold,
            growth_delta: growth_sub(s.semantic_history.growth_rewards, root.semantic_history.growth_rewards),
            run_rng_counters,
            objective_centi: victory_objective_centi(root, &s, content, &base),
            actions: e.actions,
        };
        cands.push(PoolCand { entry, present });
    }
    let replayed_won = cands.len();
    let keep: Vec<bool> = (0..cands.len())
        .map(|i| !(0..cands.len()).any(|j| j != i && pool_dominated(&cands[i], &cands[j])))
        .collect();
    let mut entries: Vec<VictoryPoolEntry> =
        cands.into_iter().zip(keep).filter(|(_, k)| *k).map(|(c, _)| c.entry).collect();
    let non_dominated = entries.len();
    // 目标值从高到低；打平时动作少的在前（再按原次序，排序稳定）
    entries.sort_by(|a, b| b.objective_centi.cmp(&a.objective_centi).then(a.actions.len().cmp(&b.actions.len())));
    entries.truncate(limit);
    VictoryPoolOut { victories_seen: seen, collected, replayed_won, non_dominated, limit, entries, note }
}

/// 把规划动作转成单步动作序列（`TurnSetup` 的每个选择拆成一个 `ResumeChoice`）。
fn to_oracle_actions(a: &PlannedAction) -> Vec<OracleActionJson> {
    match a {
        PlannedAction::TurnSetup { choices } => choices
            .iter()
            .flatten()
            .map(|sel| OracleActionJson::ResumeChoice {
                selected_indices: sel.clone(),
            })
            .collect(),
        PlannedAction::PlayCard {
            card_handle,
            target_handle,
            choices,
        } => vec![OracleActionJson::PlayCard {
            card_handle: *card_handle,
            target_handle: *target_handle,
            choices: choices.clone(),
        }],
        PlannedAction::UsePotion {
            potion_slot,
            target_handle,
            choices,
            ..
        } => vec![OracleActionJson::UsePotion {
            potion_slot: *potion_slot,
            target_handle: *target_handle,
            choices: choices.clone(),
        }],
        PlannedAction::EndTurn { choices } => vec![OracleActionJson::EndTurn {
            choices: choices.clone(),
        }],
    }
}

/// 从根回放路线，导出终局；核对口径同 `sts2-cli/src/outcome.rs` 的 `evaluate`。
fn replay_route(
    root: &BattleState,
    content: &Sts2Content,
    sol: &InCombatSolveResponse,
) -> Result<(OracleStepResponse, FinalStateCheck), KernelError> {
    let mut state = root.clone();
    let mut last = StepOutcome::Completed;
    let mut issues = Vec::new();
    let n = sol.actions.len();
    'outer: for (i, a) in sol.actions.iter().enumerate() {
        let steps = to_oracle_actions(a);
        if steps.is_empty() {
            continue;
        }
        for step in steps {
            last = apply_oracle_action(&mut state, content, step)?;
        }
        if matches!(last, StepOutcome::CombatEnded { .. }) && i + 1 < n {
            issues.push(format!(
                "combat ended at action {} but {} more actions follow",
                i + 1,
                n - i - 1
            ));
            break 'outer;
        }
        if matches!(last, StepOutcome::NeedsChoice(_)) {
            issues.push(format!("left at a pending choice after action {}", i + 1));
            break 'outer;
        }
    }
    let replay_won = matches!(last, StepOutcome::CombatEnded { won: true });
    let replay_hp_lost = state.player.cumulative_hp_lost - root.player.cumulative_hp_lost;
    let claimed_won = sol.stats.won;
    let claimed_hp_lost = sol.stats.hp_lost;
    if replay_won != claimed_won {
        issues.push(format!("won mismatch: search {claimed_won}, replay {replay_won}"));
    }
    if claimed_won && replay_won && replay_hp_lost != claimed_hp_lost {
        issues.push(format!(
            "hpLost mismatch: search {claimed_hp_lost}, replay {replay_hp_lost}"
        ));
    }
    let final_hp = state.player.current_hp;
    let fs = export_oracle_response(&mut state, content, last);
    Ok((
        fs,
        FinalStateCheck {
            consistent: issues.is_empty(),
            replay_won,
            replay_hp_lost,
            final_hp,
            claimed_won,
            claimed_hp_lost,
            issues,
        },
    ))
}

// ---------------------------------------------------------------------------------------------
// C ABI
// ---------------------------------------------------------------------------------------------

#[unsafe(no_mangle)]
pub extern "C" fn sts2_rs_resident_abi_version() -> u32 {
    catch_unwind(|| RESIDENT_ABI_VERSION).unwrap_or(0)
}

/// 建常驻句柄。`config_ptr` 为空或 `config_len` 为 0 时用缺省配置。成功返回非零句柄，
/// 配置 JSON 不合法或内部错误返回 0。
///
/// # Safety
/// `config_ptr` 为空，或可读 `config_len` 字节。
#[unsafe(no_mangle)]
pub unsafe extern "C" fn sts2_rs_resident_create(config_ptr: *const u8, config_len: usize) -> u64 {
    catch_unwind(AssertUnwindSafe(|| {
        let cfg = if config_ptr.is_null() || config_len == 0 {
            None
        } else {
            Some(unsafe { slice::from_raw_parts(config_ptr, config_len) })
        };
        resident_create(cfg).unwrap_or(0)
    }))
    .unwrap_or(0)
}

/// 销毁句柄。0 = 已销毁；-1 = 句柄不存在（或已销毁）；-2 = 内部 panic。
#[unsafe(no_mangle)]
pub extern "C" fn sts2_rs_resident_destroy(handle: u64) -> i32 {
    match catch_unwind(|| resident_destroy(handle)) {
        Ok(true) => 0,
        Ok(false) => -1,
        Err(_) => -2,
    }
}

/// 释放句柄留着的搜索资源。返回释放的套数（≥ 0）；-1 = 句柄不存在；-2 = 内部 panic。
#[unsafe(no_mangle)]
pub extern "C" fn sts2_rs_resident_trim(handle: u64) -> i32 {
    match catch_unwind(|| resident_trim(handle)) {
        Ok(Some(n)) => n.min(i32::MAX as usize) as i32,
        Ok(None) => -1,
        Err(_) => -2,
    }
}

/// 在句柄上求解。返回 0 时 `*out_ptr/*out_len` 是响应 JSON（任何求解结果，包括请求不合法、
/// 句柄无效、内核 panic，都是 0 + 响应里的 `status`），调用方用 `sts2_rs_free_buffer` 释放一次。
/// -1 = 指针参数为空；-2 = 连响应都写不出来。
///
/// # Safety
/// `req_ptr` 可读 `req_len` 字节；`out_ptr` / `out_len` 是有效的可写指针。
#[unsafe(no_mangle)]
pub unsafe extern "C" fn sts2_rs_resident_solve(
    handle: u64,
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
        let resp = resident_solve(handle, req);
        serde_json::to_vec(&resp).ok()
    }));
    match res {
        Ok(Some(bytes)) => unsafe { crate::write_owned_bytes(bytes, out_ptr, out_len) },
        _ => -2,
    }
}

/// 句柄的统计与配置（JSON，`ResidentHandleInfo`）。0 = 成功；-1 = 句柄不存在或指针为空；-2 = 内部错误。
///
/// # Safety
/// `out_ptr` / `out_len` 是有效的可写指针。成功时调用方用 `sts2_rs_free_buffer` 释放一次。
#[unsafe(no_mangle)]
pub unsafe extern "C" fn sts2_rs_resident_info(
    handle: u64,
    out_ptr: *mut *mut u8,
    out_len: *mut usize,
) -> i32 {
    if out_ptr.is_null() || out_len.is_null() {
        return -1;
    }
    let res = catch_unwind(AssertUnwindSafe(|| {
        resident_info(handle).map(|info| serde_json::to_vec(&info).ok())
    }));
    match res {
        Ok(Some(Some(bytes))) => unsafe { crate::write_owned_bytes(bytes, out_ptr, out_len) },
        Ok(None) => -1,
        _ => -2,
    }
}
