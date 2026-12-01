# 常驻句柄入口（`sts2-ffi`）调用说明（2026-12-01）

分支 `ffi/resident-handle`。按 `docs/LAPLACE-INTERFACE-DECISIONS-2026-12-01.md` 第 1 节：C# 外壳进程经 P/Invoke 常驻调用 `sts2-ffi`，建一次句柄、连续求解数万场。代码在 `sts2-ffi/src/resident.rs`（请求 / 响应类型、句柄表、C ABI）与 `sts2-search/src/coordinator.rs` 的 `SolverResources`（资源池与线程池可由调用方持有）。已有入口（单步、通用求解两个、宿主求解）的请求、响应与行为不变：`sts2_rs_step_oracle` 只是把单步执行与导出拆成共用函数（逻辑逐行照搬），能力 JSON 多一个 `residentAbiVersion` 字段，几个原来没包的小导出（`sts2_rs_abi_version`、取消令牌创建、`sts2_rs_free_buffer`）补了 `catch_unwind`；`host_wire.rs` 没有改。

## 1. 版本

| 量 | 值 | 说明 |
|---|---|---|
| `ABI_VERSION`（`sts2_rs_abi_version()`、能力 JSON 的 `abiVersion`、已有入口响应的 `abiVersion`） | **仍为 1** | 游戏内 C# 宿主（`upstream/CombatSolver/src/Runtime/InCombatRustKernelBridge.cs:162`、`:181`，`InCombatRustKernelContracts.cs:584`）三处逐字比对 1，宿主请求的 `abiVersion` 也必须等于它（`host_wire.rs`）。这次只新增导出函数、已有入口行为不变，升它反而会让现有宿主拒绝加载库 |
| `RESIDENT_ABI_VERSION`（`sts2_rs_resident_abi_version()`、能力 JSON 新增的 `residentAbiVersion`、常驻响应的 `residentAbiVersion`） | 1 | 常驻句柄这组入口自己的版本；以后改这组入口的请求 / 响应形状就升它。能力 JSON 多一个字段，C# 宿主的反序列化（`System.Text.Json` 缺省选项）忽略未知字段 |

## 2. 函数签名（C）

```c
#include <stdint.h>
#include <stddef.h>

uint32_t sts2_rs_resident_abi_version(void);

/* 建句柄。config 为 NULL 或 len 为 0 时用缺省配置。成功返回非零句柄；配置 JSON 不合法返回 0。 */
uint64_t sts2_rs_resident_create(const uint8_t *config_json, size_t config_len);

/* 0 = 已销毁；-1 = 句柄不存在（含已销毁）；-2 = 内部错误。 */
int32_t  sts2_rs_resident_destroy(uint64_t handle);

/* 释放句柄留着的搜索资源。返回释放的套数（>= 0）；-1 = 句柄不存在；-2 = 内部错误。 */
int32_t  sts2_rs_resident_trim(uint64_t handle);

/* 求解。返回 0 时 *out_ptr / *out_len 是响应 JSON（UTF-8），用 sts2_rs_free_buffer 恰好释放一次。
   任何求解结果——包括请求不合法、句柄无效、内核 panic——都是 0 + 响应里的 status。
   -1 = 指针参数为空（没有响应）；-2 = 连响应都写不出来（没有响应）。 */
int32_t  sts2_rs_resident_solve(uint64_t handle, const uint8_t *req_json, size_t req_len,
                                uint8_t **out_ptr, size_t *out_len);

/* 句柄的统计与配置（JSON）。0 = 成功（用 sts2_rs_free_buffer 释放）；-1 = 句柄不存在或指针为空；-2 = 内部错误。 */
int32_t  sts2_rs_resident_info(uint64_t handle, uint8_t **out_ptr, size_t *out_len);

/* 已有：释放上面返回的缓冲区。 */
void     sts2_rs_free_buffer(uint8_t *ptr, size_t len);
```

句柄是句柄表里的整数，不是指针：销毁后再用得到 `-1` / `invalid_handle`，不会是野指针；从 1 起递增、进程内不复用。

## 3. 句柄配置（`create` 的 JSON，全部可选）

| 字段 | 类型 | 缺省 | 说明 |
|---|---|---|---|
| `maxPooledResourceSets` | 整数 | 1 | 求解结束后最多留几套搜索资源等下次复用。并行度 1 的顺序求解只用 1 套；束宽组合 `portfolioSchedulingMode: "Parallel"` 时一次求解会同时借多套。0 = 不留，每次求解重新分配（最省内存、最慢） |
| `retainNodeLimit` | 整数或 null | null | 某次求解展开的节点数超过它时，求解结束后自动 `trim`。资源块（竞技场、打包局面区）的容量随单次求解的节点数长大、之后不缩，这个开关让偶尔的大求解不把常驻内存一直撑在高位 |

不认识的键 → `create` 返回 0。

## 4. 求解请求

```json
{
  "requestId": "fight-123",
  "liveState": { "...": "LiveStateJson，与宿主请求的 liveState 同一格式；actIndex / mapCol / mapRow 写在这里面" },
  "policy": { "useBeamWidthPortfolio": true, "beamWidth": 24, "maxNodes": 5000, "maxCardBranchesPerNode": 64, "allowRandomCards": true, "maxTurns": 28 },
  "maxNodes": 5000,
  "timeBudgetMs": 0,
  "maxDegreeOfParallelism": 1,
  "returnFinalState": true,
  "routeAlternatives": 1
}
```

| 字段 | 必填 | 说明 |
|---|---|---|
| `requestId` | 否 | 原样带回 |
| `liveState` | 是 | `sts2_kernel::snapshot::LiveStateJson`。导入走 `import_live_state`，与 `sts2 bench` 读根状态文件、宿主入口导入是同一函数 |
| `policy` | 否 | **`sts2_search::SearchPolicy` 的部分覆盖**，与 `tools/policy-lab/policies/*.json`、`sts2 bench --policy` 同一格式与规则：基准是 `SearchPolicy::default()` 但 `timeBudgetMs = 0`；对象逐键递归合并、其它值整体替换；不认识的键（含嵌套在整体替换的值里的）报 `invalid_policy`。不给就是基准策略。可以直接把 `prod.json`、`fast-normal.json` 的内容放进来 |
| `maxNodes` | 否 | 节点上限，覆盖策略里的 `maxNodes`。必须 ≥ 1 |
| `timeBudgetMs` | 否 | 时间预算（毫秒），覆盖策略里的值；**0 或不给 = 不限时，只按节点截断**（与宿主入口 `host_v1` 永远限时不同）。给了非 0 时按墙钟截断，结果随机器负载变化 |
| `maxDegreeOfParallelism` | 否 | 单场搜索的并行度，1–16。不给时取策略里的值，策略里也没写就是 1。不限时下任意并行度结果逐字相同（`docs/DOP-DETERMINISM-2026-12-01.md`） |
| `returnFinalState` | 否 | 为真时把求出的路线从根用单步执行走一遍（与 `sts2_rs_step_oracle` 同一段代码 `apply_oracle_action` / `export_oracle_response`），响应带终局完整状态与随机数流，并核对胜负与掉血 |
| `routeAlternatives` | 否 | 预留（约定第 4 节的多路线分组）。**本次未实现**：1 或不给 = 缺省；大于 1 时照常只返回最优一条，响应的 `routeAlternatives` 写明 `implemented: false`；0 = `InvalidRequest` |
| `debugInjectPanic` | 否 | 测试用：在搜索的第一个进度回调里 panic，验证 panic 不越过 FFI 边界 |

顶层不认识的键 → `InvalidRequest`（`invalid_request_json`）。

**为什么策略用 `SearchPolicy` 而不是宿主的 `HostPolicyDto`**：宿主 DTO 是白名单（`deny_unknown_fields`，`evalWeightSet`、`defeatRescue`、`accelerations`、`transpositionEntryLimit` 下发不了），映射时永远限时、`maxTurns` 写死（审计 §4.1）；`SearchPolicy` 是通用入口已经在用、全部字段都能下发的现成 DTO，极速档与生产档的策略文件也是这个格式。定价（`pricing`）是 `SearchPolicy` 的字段，随主线的定价收拢一起可下发，常驻入口不用另改。

## 5. 求解响应与终止状态

```json
{
  "residentAbiVersion": 1,
  "requestId": "fight-123",
  "status": "Won",
  "errorCode": null,
  "error": null,
  "won": true,
  "hpLost": 3,
  "effectiveBudget": { "maxNodes": 5000, "timeBudgetMs": 0, "maxDegreeOfParallelism": 1 },
  "solution": { "actions": [ ... ], "score": 0, "nodesExpanded": 4812, "terminalCardsHint": [ ... ], "stats": { ... } },
  "finalState": { "abiVersion": 1, "outcome": "CombatEnded", "won": true, "state": { ... }, "rngStreams": { ... }, "pendingChoice": null, "errorCode": null, "error": null },
  "finalStateCheck": { "consistent": true, "replayWon": true, "replayHpLost": 3, "finalHp": 62, "claimedWon": true, "claimedHpLost": 3, "issues": [] },
  "routeAlternatives": null,
  "elapsedMs": 9.7
}
```

- `solution`：`sts2_search::InCombatSolveResponse`，与通用入口的 `solution` 同一格式（动作序列是 `PlannedAction`：`TurnSetup` / `PlayCard` / `UsePotion` / `EndTurn`，内嵌选择）。
- `finalState`：就是 `sts2_rs_step_oracle` 的响应（`OracleStepResponse`），没有新造格式。回放时 `TurnSetup` 的每个选择拆成一个 `ResumeChoice`，其余动作一对一。
- `finalStateCheck`：口径同 `sts2-cli/src/outcome.rs` 的 `evaluate`（`sts2 bench` 的回放核对）：走完全部动作、战斗没有提前结束、没停在待决选择上、胜负与搜索一致、赢的路线累计掉血（`cumulativeHpLost` 之差）一致，才是 `consistent: true`。
- `elapsedMs` 与 `solution.stats.elapsedMs` 是计时字段，**除这两个字段外，同一请求的响应逐字相同**（第 7 节）。

### 终止状态 `status`

| 值 | 判定条件 | 有没有路线 |
|---|---|---|
| `Won` | 搜索按节点上限停下或自然结束（没到时），返回的路线打赢（`solution.stats.won`）；要了终局时回放也一致 | 有 |
| `Lost` | 同上，但返回的路线没打赢：玩家死亡，或到回合上限（`maxTurns`）仍未结束。没有区分这两种，看 `finalState` 或 `solution.stats` | 有 |
| `Timeout` | `timeBudgetMs > 0` 且搜索因为到时而停下（终止原因含 `TimeLimit`，或搜索耗时 ≥ 预算）。仍返回到时为止最好的路线，`won` 是那条路线的胜负 | 有 |
| `Unsupported` | 导入、搜索或终局回放时内核报 `Unsupported`：未知的牌 / 遗物 / 能力 / 药水 / 遭遇 / 角色等 ID，或内核明确不支持的机制。`errorCode: "unsupported"`，`error` 写种类与 ID | 无（回放阶段才遇到时有 `solution`） |
| `InvalidRequest` | 请求本身不合法。`errorCode`：`invalid_request_json`（JSON 解析失败或顶层有不认识的键）、`invalid_policy`（策略覆盖不合法）、`invalid_budget`（`maxNodes` < 1 或并行度不在 1–16）、`invalid_route_alternatives`（0）、`snapshot_import`（`liveState` 导入失败且不是不支持）、`hard_potion_policy_unsatisfied`（硬性药水要求做不到）、`invalid_handle`（句柄不存在或已销毁）、`handle_busy`（同一句柄正在别的线程上求解） | 无 |
| `InternalError` | 内核内部错误。`errorCode`：`rust_kernel_panic`（panic，`error` 带 panic 消息）、`search_error`（搜索返回了非「不支持」的错误）、`route_replay_failed`（要了终局但路线回放报错）、`route_replay_mismatch`（回放与搜索声称不一致，`finalStateCheck.issues` 写原因；`solution` 与 `finalState` 照常给出，便于排查） | 视情况 |

## 6. 线程约定

- **多个句柄可以在不同线程上同时用，互不影响结果**：每个句柄有自己的资源池与线程池（测试 `concurrent_handles_do_not_interfere`：3 个线程各开一个句柄、各按不同次序把 4 根解 3 轮，结果与单线程顺序求解逐字相同）。
- **同一句柄不可重入**：同一时刻只允许一个 `solve`；第二个调用不排队、不阻塞，立即返回 `InvalidRequest` / `handle_busy`（测试 `same_handle_is_not_reentrant`）。要并行就开多个句柄。`trim`、`info`、`destroy` 可以在任何线程上随时调用：`trim` 只释放池里闲着的资源，正在用的那套求解结束后照常归还；`destroy` 一个正在求解的句柄时，求解照常做完，句柄的资源在那之后释放。
- 句柄可以在线程之间传递（同一时刻一个线程用即可），不绑定创建它的线程。
- 并行度 > 1 时句柄按并行度懒建 rayon 线程池（每个并行度一个，留到句柄销毁）；并行度 1 不建线程，搜索就在调用线程上跑。

### 一次求解路径上的全局状态（审计 §4.2）怎么处理的

| 全局状态 | 处理 | 理由 |
|---|---|---|
| `PASS_RESOURCE_POOL`（进程级资源池，最多 2 套） | **搬进句柄**（`SolverResources` 的池，上限可设、可 `trim`） | 句柄求解时把自己的 `SolverResources` 装到调用线程（`with_solver_resources`），`PassResources::acquire` 先看线程上装没装；没装（已有入口、`sts2-cli`）照旧用进程级池，行为不变 |
| `SEARCH_THREAD_POOLS`（按并行度懒建的 17 个 rayon 池） | **搬进句柄** | 并发的多个句柄不再共用、互抢同一个池 |
| 束宽组合并行调度每次新建的 rayon 池（`portfolio.rs`） | 没搬；**句柄的资源池已带进成员线程** | 只在 `portfolioSchedulingMode: "Parallel"` 且并行度 > 1 时出现（极速档、生产档都不用）。每次新建 / 销毁线程只是耗时，不影响结果；成员线程里的求解通过 `with_solver_resources` 用同一个句柄的资源池 |
| `TimeWatchdog`（限时时每趟起一个线程） | 没搬 | 只在 `timeBudgetMs > 0` 时出现，线程随那一趟结束，不留状态；限时本来就按墙钟截断 |
| `AUTOPLAYS`（线程局部，单动作自动出牌上限） | 不需要 | 每个动作开始时重置，按线程隔离 |
| `ref_trace` / `opening_export`（诊断接收器） | 不需要 | 只在显式安装时启用，FFI 从不安装 |
| `STS2_ADAPTIVE_TRACE` 环境变量（`OnceLock`） | 不需要 | 只控制 stderr 诊断输出，不影响结果 |
| `EMPTY_STATIC_CTX`、内容元数据表、排序表（`LazyLock` / `OnceLock`） | 不需要 | 只读 |
| `GLOBAL_SYMS`（`sts2-kernel/src/state.rs:96`，字符串驻留表；审计没列，本次查到） | **搬不动**，对结果中性 | `BattleState` 里的 `Cow<'static, str>` 与打包局面里的 `u16` 符号号都依赖这张进程级表，拆成每句柄一份要改内核数据结构。它只在遇到没见过的字符串时增长（每个新字符串泄漏一份 `Box<str>`），上限 65 535 个，满了退回逐份存字符串；同一版本游戏内容的字符串集合是有界的，常驻数万场不会无界增长。符号号只在打包 / 解包内部往返、不进排序与比较：确定性测试里「中间夹别的局面再解」（会先驻留别的根的字符串）逐字相同 |
| `HOOK_CACHE_THREAD_SEED` / 线程局部钩子缓存修订号 | 不需要 | 只用于钩子缓存失效判断 |
| 句柄表 `HANDLES`（新增，进程级 `Mutex<HashMap>`） | — | 只存句柄；查表时短暂加锁，求解期间不持锁 |

## 7. 确定性

- 不限时（`timeBudgetMs` 为 0）时，同一句柄上同一请求先后求解两次、以及中间夹着解别的局面再解，响应**除计时字段 `elapsedMs`、`solution.stats.elapsedMs` 外逐字相同**；新句柄上也相同。测试 `deterministic_on_same_handle_and_across_handles` 对并行度 1 与 2 各做一遍（带 `returnFinalState`，比较的规范化 JSON 约 44.8 KB，含终局完整状态与随机数流）。
- 限时（`timeBudgetMs > 0`）时按墙钟截断，结果随负载变化，不保证可复现。
- 依据：每次从池里取资源都 `reset_for_new_solve`、置换表换代且淘汰游标归零（`8a53c1c`），取到哪套、上次解的是什么不影响结果；panic 后借出的那套资源直接释放、不回池（下一节）。

## 8. panic

- 所有 `extern "C"` 函数（新增的 6 个与已有的全部：`sts2_rs_abi_version`、`sts2_rs_capabilities`、`sts2_rs_step_oracle`、三个求解入口、取消令牌三个、`sts2_rs_free_buffer`）都包了 `catch_unwind`，panic 不会越过 FFI 边界。
- 常驻求解里的 panic 变成 `status: "InternalError"`、`errorCode: "rust_kernel_panic"` 的正常响应（返回码仍是 0）。
- **panic 之后句柄照常可用**（二选一里选的是「可继续用」）：panic 展开时，借出的那套搜索资源直接释放、不放回池里（`PooledPassResources::drop` 看 `std::thread::panicking()`，进程级池也一样）；随后句柄把池里留着的其余资源也清掉，等于回到刚建好时的状态。线程池不受影响（rayon 把工作线程上的 panic 传回调用方，线程本身留着）。测试 `panic_becomes_internal_error_and_handle_stays_usable`：panic 后 `info.panics = 1`、`pooledResourceSets = 0`，再解同一根与 panic 前逐字相同。
- `info` 里的 `panics` 计数可以拿来报警。若外壳想更保守，panic 后自己 `destroy` 再 `create` 也可以。
- 前提：库按缺省的 `panic = "unwind"` 编译（工作区 `Cargo.toml` 没有改成 abort）。

## 9. 内存约定

- 返回的缓冲区由 Rust 分配，调用方用 `sts2_rs_free_buffer(ptr, len)` 恰好释放一次（与已有入口相同）。
- 句柄常驻的大头是池里留着的搜索资源（竞技场、打包局面区、置换表、探针 / 推演缓存），容量停在这个句柄解过的最大一次求解的水平，之后复用、不再长。控制手段：
  - `maxPooledResourceSets`：留几套（缺省 1；0 = 不留）。
  - `retainNodeLimit`：单次求解节点数超过它就在求解结束后自动 `trim`。
  - `sts2_rs_resident_trim(handle)`：随时显式释放，句柄回到刚建时的大小（线程池除外，线程数固定、不随求解增长）。
  - `sts2_rs_resident_destroy(handle)`：释放全部。
- 实测（`sts2-ffi/tests/resident_memory.rs`，单独一个进程，macOS 用 `mach_task_basic_info.resident_size` 取进程常驻集，每次求解后采样）：同一句柄把 4 根小普通战（守门语料 `s4026-high-risk-f002 / f012 / f025 / f028`，束宽 24 / 节点 5 千、自适应分级开）轮流解 400 次：

  | 量 | 数值 |
  |---|---|
  | 进程开始 | 3.5 MB |
  | 前 50 次 均值 / 最大 | 89.4 / 91.6 MB |
  | 后 50 次 均值 / 最大 | 91.6 / 91.6 MB |
  | 第 51–400 次常驻集的最小二乘斜率 | 0.00 KB / 次 |
  | `trim`（释放 1 套）后 / `destroy` 后 | 91.6 / 91.6 MB |

  （主线合入定价收拢之后、本分支变基后的一次；变基前跑了两次，前 / 后 50 次均值 89.5–89.6 / 91.8 MB，斜率 0.00–0.12 KB / 次。）

  第一次求解就把资源块分配到位（约 86 MB，置换表等按固定下限分配），之后不随次数增长。`trim` / `destroy` 之后**进程常驻集没有立刻下降**：内存已经还给分配器，macOS 的系统分配器不立刻把页还给系统；下一次求解会从分配器复用这些页，不会叠加。测试的判据是「后 50 次比前 50 次多出不到 16 MB、且斜率不到 16 KB / 次」。
- 没有做的：按字节给单套资源设上限（资源块的大小没有便宜的精确量法，`retainNodeLimit` 按节点数近似）。

## 10. C# P/Invoke 声明示例（只写声明，没有编译或运行）

```csharp
using System;
using System.Runtime.InteropServices;

internal static unsafe class RustResidentKernel
{
    private const string Lib = "sts2_combat_rs";   // libsts2_combat_rs.dylib / sts2_combat_rs.dll

    [DllImport(Lib, CallingConvention = CallingConvention.Cdecl)]
    public static extern uint sts2_rs_resident_abi_version();

    [DllImport(Lib, CallingConvention = CallingConvention.Cdecl)]
    public static extern ulong sts2_rs_resident_create(byte* configJson, nuint configLen);

    [DllImport(Lib, CallingConvention = CallingConvention.Cdecl)]
    public static extern int sts2_rs_resident_destroy(ulong handle);

    [DllImport(Lib, CallingConvention = CallingConvention.Cdecl)]
    public static extern int sts2_rs_resident_trim(ulong handle);

    [DllImport(Lib, CallingConvention = CallingConvention.Cdecl)]
    public static extern int sts2_rs_resident_solve(ulong handle, byte* reqJson, nuint reqLen,
                                                    out nint outPtr, out nuint outLen);

    [DllImport(Lib, CallingConvention = CallingConvention.Cdecl)]
    public static extern int sts2_rs_resident_info(ulong handle, out nint outPtr, out nuint outLen);

    [DllImport(Lib, CallingConvention = CallingConvention.Cdecl)]
    public static extern void sts2_rs_free_buffer(nint ptr, nuint len);
}
```

调用顺序：`create` 一次 → 每场 `solve`（把 `outPtr/outLen` 拷成 `byte[]` 后立刻 `sts2_rs_free_buffer`）→ 隔一段时间或内存超阈值时 `trim` → 退出前 `destroy`。并行时每个工作线程一个句柄。

## 11. 测试与验证

```bash
cargo test --release -j 3 -p sts2-ffi -p sts2-cli -p sts2-search
```

看内存与确定性的数字：

```bash
cargo test --release -j 3 -p sts2-ffi --test resident --test resident_memory -- --nocapture
```

- `sts2-ffi/tests/resident.rs`：版本与生命周期、非法 / 不支持的请求、只限节点与终局回放核对（4 根）、限时、确定性（并行度 1 / 2）、多句柄并发、panic 后可用、同句柄不可重入、`trim` 与上限。
- `sts2-ffi/tests/resident_memory.rs`：常驻内存（单独进程）。
- `sts2-ffi/examples/resident_replay_check.rs`：经 C ABI 逐根求解并回放，打印每根的状态与回放核对（`docs/FAST-PRESET-2026-12-01.md` 的 20 根抽查用它）。
- 没有验证：真的从 C# 进程经 P/Invoke 调用（上面的声明没有编译过）；Linux / Windows 上的内存读数路径（只在 macOS 上跑过）；连续数万场的长时间常驻（只跑了 400 次）。
