# 整局外壳第一块：进程内求解 + 进程内回放（2026-12-01）

分支 `tools/laplace-host`。对应 `plan/step1-plan.md` 第 7 节第 1 件：C# 离线宿主**在进程内**经 P/Invoke 调 Rust 常驻句柄求解，把路线放回真游戏回放，全程不起 `sts2` 子进程；量回放耗时与连跑内存。协议、快照接口、测试模式修正、界面硬约束不在本轮。

标注约定同前：「实测」是本轮运行的输出；「读码」是读源码确认的；「推断」是没有验证的判断。**所有运行都有负载**（机器上另有两个任务，`uptime` 负载 5~6），耗时只看量级。

## 1. 结论

| 项 | 结果 |
|---|---|
| 1 内核桥 | **通**（实测）。`RustKernelBridge` 按给定路径加载动态库、核对主 ABI = 1 与常驻 ABI = 1、建一个常驻句柄长驻；`reference/ffi-resident-handle` 文档第 10 节的 P/Invoke 声明照写即可编译运行。 |
| 2 进程内回放 | **通**（实测）。新增 C ABI `sts2_rs_route_trace`：一次调用把整条路线从根走一遍，返回每步的内核状态与每个选择窗口，与原来「每步起 `sts2 step-host`、根 + 全部前缀重放」的响应逐项相同（Rust 测试逐步核对）；对路线长度线性。 |
| 3 整场闭环 | **通**（实测）。抓状态 → 常驻求解（`returnFinalState`）→ 取逐步信息 → 回放到胜利 → 终局摘要比较。3 次连跑共 **463 场**战斗回放全部 `completed`，终局摘要 8 项（结局 + 七项）**463/463 全部一致**。 |
| 4 与子进程版对照 | 同样 6 局 33 场：路线（规范 JSON 指纹）、求解自称、回放结局、终局生命、终局摘要比较结果 **33/33 相同**；有 1 场展开节点数差 1（87562 / 87561，路线相同）。查清：`sts2 bench` 自己对同一根连跑 3 次就得到 87561 / 87563 / 87564，是**求解器跨进程的节点数不确定**，与进程内无关（第 4 节）。 |
| 5 耗时 | 每场回放中位 **12.6 ms**（真游戏执行 5.9 + 内核取步 5.6），子进程版 420 ms（约 33 倍）；内核取步 5.6 ms 对 384 ms。抓状态约 1 ms、构造请求 0.1 ms、求解响应解析 0.1 ms、终局比较 0.1 ms。一局（12 个房间）非求解开销占 **19~26%**，其中战斗内（抓状态 + 构造请求 + 回放 + 比较）只占 **5~6%**，其余是摸底局外流程的静默判定等（第 5 节）。 |
| 5 连跑内存 | 同一进程 215 场（36 局）：托管堆（强制全量 GC 后）**40~43 MB 平稳**，第 50 场后斜率 0.002 MB/场；进程常驻集第 50 场后均值 297 → 320 MB，斜率 +0.09 MB/场（不 trim）/ −0.015 MB/场（每 10 场 trim）。不增长（第 6 节）。中途查出并修掉一处**宿主自己**的托管堆泄漏（存了 `JsonValue` 的克隆，挂住整份响应文档）。 |
| 5 panic / 不支持 | 注入 panic → `InternalError` / `rust_kernel_panic`，宿主不崩；之后再解同一根与 panic 前**逐字相同**，句柄接着跑完 215 场。不认识的遗物 → `Unsupported`；不认识的顶层键 → `InvalidRequest` / `invalid_request_json`（第 7 节）。 |
| 存档比对 | 本轮 24 次宿主运行，每次运行前后存档目录（5308 项）、游戏 mods 目录（503 项）、模组用户目录（75 项）**全部无差异**；运行前后都没有游戏本体进程。 |

## 2. 代码

| 位置 | 内容 |
|---|---|
| `sts2-ffi/src/route_trace.rs`（新） | `sts2_rs_route_trace` / `sts2_rs_route_trace_version`、`derived_costs`（照抄 `sts2-cli/src/step_host.rs`）、`compact_response` |
| `sts2-ffi/src/lib.rs` | 只加一行 `pub mod route_trace;` |
| `sts2-ffi/tests/route_trace.rs`（新） | 与逐步从根重放逐项核对、瘦身版核对、错误路径 |
| `tools/laplace-host/`（新，独立 C# 工程） | `RustKernelBridge.cs`（内核桥）、`LaplaceCombat.cs`（整场闭环与子进程对照模式）、`LaplaceHostProgram.cs`（多局连跑、计时、内存采样）、`RunGuards.cs`（不让一局走到死亡）、`StaticCensus.cs`（排查托管堆用）、`run.sh`（保护包装）、`compare_runs.py`（两次运行逐场对照） |

`tools/lockstep-host/` 与 `tools/laplace-host-spike/` 的文件一个没改：工程用 `Compile Include` 链接两边全部源文件，本目录以 `partial class RustLockstepFuzzer` 扩展、直接用它们的私有工具（`TryCaptureJson`、`MapRouteAction`、`RouteCardSelector`、`IndexRustCards`、`CompareTerminalSummary`、`PatchCombatEnd` 等）。摸底的战斗入口 `RustLockstepFuzzer.SpikeFight` 用 Harmony 前缀改道到 `LaplaceCombat`（不注入 `__args`）；局外流程（`RunShell`）原样使用。构建产物在 `target/laplace-host/build/`。

## 3. 内核桥（`RustKernelBridge`）

### 3.1 接口

```csharp
var bridge = new RustKernelBridge("/绝对路径/libsts2_combat_rs.dylib", createConfigJson: null);
KernelSolveResult r = bridge.Solve(requestUtf8);   // Status / ErrorCode / Error / Response / CallMs / ParseMs / RustElapsedMs
RouteTraceResult t = bridge.RouteTrace(traceUtf8); // Response / CallMs / ParseMs / RustElapsedMs / Error
int freed = bridge.Trim();                         // 释放的套数；负数 = 句柄无效等
JsonObject? info = bridge.Info();                  // solves / panics / trims / pooledResourceSets …
bridge.Dispose();                                  // destroy
```

- **加载**：`NativeLibrary.Load(给定绝对路径)` 后 `NativeLibrary.SetDllImportResolver(本程序集, …)`，只对 `"sts2_combat_rs"` 返回这个句柄，不走系统搜索路径。一个程序集只能装一个解析回调，所以一个进程只能用一个库路径（换路径抛异常）。宿主启动时打印库的路径、大小、修改时间与两个 ABI 版本，用来确认加载的是刚编的库。
- **版本**：`sts2_rs_abi_version()` 必须是 1、`sts2_rs_resident_abi_version()` 必须是 1，否则构造时抛异常。`sts2_rs_route_trace` 是可选导出（`NativeLibrary.TryGetExport` 探测），没有时 `HasRouteTrace` 为假。
- **P/Invoke 声明**：照 `reference/ffi-resident-handle.md` 第 10 节（`byte*` + `nuint` 传请求，`out nint` + `out nuint` 取响应，全部可直接传的类型，`CallingConvention.Cdecl`）。那份声明本轮第一次真正编译、运行，照写无误。
- **终止状态**：`Won / Lost / Timeout / Unsupported / InvalidRequest / InternalError` 一一映射成枚举 `KernelSolveStatus`；另加两种桥自己的失败：`TransportError`（返回码非 0，约定上此时没有响应缓冲区）、`BadResponse`（响应 JSON 解析不了或状态不认识）。`errorCode` / `error` 原样带出。

### 3.2 内存约定

- 请求缓冲区：C# 的 `byte[]`，调用期间用 `fixed` 钉住；Rust 只在调用内读，不保留指针。
- 响应缓冲区：Rust 分配（`write_owned_bytes`：`Box<[u8]>` 交出所有权），C# 拷成 `byte[]` 后在 `finally` 里立刻 `sts2_rs_free_buffer(ptr, len)`，**恰好一次**，长度用 Rust 给的原值（读码：释放端按 `(ptr, len)` 重建 `Box<[u8]>`，长度必须一致）。返回码非 0 时不释放（没有缓冲区）。
- **托管侧的坑（实测）**：`JsonNode.Parse` 出来的值节点背后挂着整份响应的 `JsonDocument`，`DeepClone()` 出来的值节点也一样。把它存进长期保存的对象（本轮最初的版本把 `solution.nodesExpanded` 的克隆放进每场记录、记录又全部留在一个列表里），每场就留下一整份响应，215 场托管堆从 42 MB 涨到 98 MB。改成只存基本值（`GetValue<long>()`）并不再长期持有记录后平稳（第 6 节）。外壳以后存战斗日志时要注意。

### 3.3 线程约定

- 一个进程一个桥、一个句柄（`plan/step1-plan` 第 2 节：一进程一局，多局靠多进程）。
- 同一句柄不可重入（Rust 侧会立即回 `handle_busy`）：桥用一把锁串行化 `Solve` / `Trim` / `Info` / `Dispose`，所以多线程调用同一个桥只会排队，不会出错。要并行就开多个桥实例——但解析回调是进程级的，多个实例只能用同一个库路径。
- `RouteTrace` 不占句柄、无状态，不加锁。
- 并行度：请求里的 `maxDegreeOfParallelism`，本轮全部是 1（与 `sts2 bench --dop 1` 对照）。

### 3.4 请求的构造

`{"requestId":…,"liveState":<抓到的根 JSON 原文>,"policy":<prod.json 或 prod-boss.json 原文>,"maxDegreeOfParallelism":1,"returnFinalState":true}`，直接拼字符串，不对根做第二次序列化（根本来就要 `ToJsonString` 一次算指纹）。首领房（根的 `roomType == "Boss"`）用 `prod-boss.json`，与 `sts2 bench --boss-policy` 的判定相同（读码：`bench.rs` 的 `pick_policy` 按 `static_ctx.room_type`）。常驻入口的策略基准与 `sts2 bench` 一样是「缺省策略、不限时」再叠覆盖表（读码）。

## 4. 进程内回放

### 4.1 原来的做法与它要的信息

`RouteReplay.cs` 的 `RunRustRouteStep`：路线第 k 步有 n 个选择时，先用「根 + 前 k 个动作 + 本步只带前 w 个选择」（w = 0..n-1）各请求一次 `sts2 step-host`，每次拿到一个 NeedsChoice 窗口（`pendingChoice` 的候选、最少 / 最多选数、能否跳过、来源，加当时的状态与 `derived.costs`，用来算路线选中那几张牌的身份键）；最后带全部选择请求一次，拿到这一步之后的状态 R_{k+1}（`MapRouteAction` 下一步要用它的手牌柄、生物 combatId、药水栏）与结局；打完那一步的响应带终局摘要。每步一个子进程，每次从根重放全部前缀，平方复杂度。

现有 C ABI 能拿到同样的东西：`sts2_rs_step_oracle` 就是 `step-host` 去掉宿主上下文（根里本来就写着 `actIndex / mapCol / mapRow`），但只能照样每步一次、从根重放；拿上一步导出的状态再导入（链式）虽然线性，可导入会把终局摘要的「开战」基线重置到导入那一刻（`reference/terminal-summary` 第 9 节第 1 条），随机数流消耗等就对不上了。常驻句柄的 `returnFinalState` 只给终局，不给逐步。所以按最小改动原则在 `sts2-ffi` 加了一个入口。

### 4.2 `sts2_rs_route_trace`

```c
uint32_t sts2_rs_route_trace_version(void);   /* 1 */
/* 返回 0 时 *out 是响应 JSON，用 sts2_rs_free_buffer 恰好释放一次；-1 = 指针为空；-2 = panic 或写不出响应。 */
int32_t  sts2_rs_route_trace(const uint8_t *req, size_t len, uint8_t **out_ptr, size_t *out_len);
```

- 请求：`{"state": 根 LiveStateJson, "actions": 路线（求解响应的 solution.actions 或 sts2 bench 的 actions）, "compact"?: bool}`。不认识的键报错。
- 做法：导入根一次，在一个状态上顺序推进。每步在**本步开始时状态的副本**上做与 `step-host` 相同的几次执行（带前 w 个选择的探测、带全部选择的正式一步），导出也在副本上做（导出会调 `modify_max_energy` 钩子，避免它动到继续推进的状态）。正式一步的结果成为下一步的起点。总代价 = 路线步数 × (1 + 本步选择数) 次单动作执行，对路线长度线性。
- 响应：`initial`（根导入后不执行动作的单步响应）、`steps[k].probes[w]`（带前 w 个选择的响应，NeedsChoice 时带 `derived.costs`）、`steps[k].response`（带全部选择的响应），每个都是 `sts2_rs_step_oracle` 的响应格式；`CombatEnded` 时带终局摘要，「开战」口径是根。推进到战斗结束、停在选择上、执行报错或某个探测不是 NeedsChoice 为止。根导入失败时整次失败，`errorCode` 同单步出口（不认识的 ID 是 `UnknownId`）。
- `compact: true`：每个响应去掉顶层 `rngStreams`、状态里的解锁池 / 其它角色牌 / 塔罗池 / 可用药水池 / 伤害历史，`cards` 只留五个战斗牌堆里的牌与待决选择的候选牌（牌组版本的副本不留）。回放读的键都保留。实测体积中位 0.38 MB（全量约 1 MB，最大 2.4 MB），C# 解析中位从约 5 ms 降到约 1 ms。宿主缺省用瘦身版（`--trace-full` 改回全量）。
- C# 侧 `RustRouteStepFromTrace` 与 `RunRustRouteStep` 逐行同一逻辑，只是响应从 `steps[k]` 取。
- 测试（`sts2-ffi/tests/route_trace.rs`，实测通过）：守门语料 14 根，常驻句柄小预算求解后对路线跑 `route_trace`，213 步、17 个选择探测，每一步的探测与正式响应都与 `step_oracle_json(根 + 前缀 + 本步)` 逐项相同（去掉只有一方带的导入告警与 `derived`）；终局响应与常驻求解的 `finalState` 相同；瘦身版 = 全量版瘦身、候选牌都在；`TurnSetup` / 不存在的牌 / 不认识的遗物 / 不认识的键 / 空指针各有断言。

## 5. 与子进程版的对照（第 4 条）

同样 6 局（铁甲战士 / 静默猎手 / 故障机器人各 2 个种子，进阶 10，每局最多 12 个房间），一次 `--solve sub --replay sub`（`sts2 bench --policy prod.json --boss-policy prod-boss.json --dop 1` + 每步 `sts2 step-host`，即摸底现状，另加同样的终局摘要比较），一次 `--solve inproc --replay inproc`（常驻句柄 + `route_trace`），并行度都是 1、都不限时。`compare_runs.py` 按（局, 第几场）对齐比较：遭遇、根状态指纹、路线指纹（键排序后的规范 JSON）、路线步数、求解自称、展开节点数、回放状态、执行步数、真游戏结局、内核结局、终局生命、战斗结束那一刻的生命 / 最大生命 / 金币、终局摘要比较的整份结果。

| 运行 | 场次 | 逐字相同 | 不同 |
|---|---|---|---|
| 最终代码（两次各 6 局，其中一局被防死规则在第 4 个房间后中止，两边相同） | 33 | **32** | 1 场展开节点数 87562 / 87561，其余全同（路线相同） |
| 第一版（防死规则与泄漏修正之前） | 38 | 37 | 同一场，87561 / 87563 |

- 第一遍比较时路线指纹全部不同：`sts2 bench` 的动作经 `serde_json::to_value` 输出，键按字母排；常驻响应按结构体字段次序。内容相同、键序不同，改成键排序后的规范 JSON 再算指纹后全部相同。
- 节点数差异的原因：拿那一场的根（`SKULKING_COLONY_ELITE`，展开约 8.8 万节点）单独 `sts2 bench` 连跑 3 次，节点数 87561 / 87563 / 87564、转移数 940752 / 940790 / 940834，路线与分数 3 次相同（实测）。即**同一个求解器二进制、同一根、`--dop 1`、不限时，跨进程的展开节点数也会差几个**，与进程内调用无关。同一进程内同一句柄连解两次逐字相同（第 7 节故障注入里的 A / A′ 比较）。推断是某处遍历次序受进程级随机状态（例如 `HashMap` 的随机哈希种子）影响，只影响节点计数、没有影响路线；`search/dop-determinism` 文档的「逐字相同」是同进程内的结论。没有定位，归搜索侧（另有任务在改搜索代码）。

## 6. 分项耗时（第 5 条，有负载）

### 6.1 每场战斗（最终对照运行 `cmp-inproc` 33 场 / `cmp-sub` 33 场；连跑 `mem-notrim` 215 场）

| 项（毫秒） | 进程内 中位 / p90 / 最大 | 子进程 中位 / p90 / 最大 | 连跑 215 场 中位 / p90 |
|---|---|---|---|
| 抓状态（`CaptureHostMetadata` + `TryCaptureJson` + 补地图坐标） | 0.9 / 1.8 / 58（首场含 JIT） | 0.9 / 1.9 / 43 | 0.5 / 1.0 |
| 构造请求（根 `ToJsonString` + 拼请求） | 0.09 / 0.28 / 2.2 | 0.06（只序列化根）| 0.06 / 0.17 |
| 求解（含调用与响应解析） | 38 / 885 / 2724 | 66 / 839 / 2630（含起进程） | 52 / 417 |
| ├ 其中响应 JSON 解析 | 0.14 / 0.44 / 0.85 | — | 0.09 / 0.13 |
| 回放合计 | **12.6** / 33 / 83 | **420** / 717 / 964 | **7.8** / 15 |
| ├ 真游戏执行（`RunRealCombatAction` 合计） | 5.9 / 18 / 73 | 9.3 / 16 / 65 | 2.8 / 6.4 |
| ├ 内核取步（进程内：`route_trace` 调用 + 解析；子进程：`step-host` 合计） | 5.6 / 14 / 21 | 384 / 692 / 874 | 4.3 / 8.4 |
| │ ├ `route_trace` 在 Rust 里（执行 + 导出 + 序列化） | 3.5 / 9.3 / 11 | — | 3.0 / 5.9 |
| │ └ C# 解析响应 | 1.1 / 4.6 / 7.6 | — | 0.55 / 1.3 |
| 终局比较（取值 + `CompareTerminalSummary` + 结局比较） | 0.12 / 0.30 / 6.1 | 0.08 | 0.07 / 0.13 |

- 路线步数中位 16（最多 48）。子进程版每场约 30~60 个子进程（每步 1 + 选择数个），每个约 10~15 ms，与摸底文档的 190~540 ms / 场同一量级。
- 求解用的是生产档（束宽 96、节点 15 万）：第一幕普通战大多几毫秒到几十毫秒就打完，精英几百毫秒到 2.7 秒。
- 动态库加载 + 建句柄约 0.1 s，宿主启动（Harmony 绕过 + ModelDb）约 0.75~1.0 s，每进程一次。

### 6.2 一局里非求解开销的比例

| 运行 | 局数（走满 12 个房间） | 总墙钟 | 求解合计 | 非求解占比 | 其中战斗内非求解（等开战 + 抓状态 + 构造请求 + 回放 + 比较） |
|---|---|---|---|---|---|
| `cmp-inproc`（进程内） | 6（5） | 13.5 s | 10.9 s | **18.9%**（走满的局中位 20.2%） | 0.74 s，**5.5%** |
| `mem-notrim`（进程内，215 场） | 36（31） | 44.4 s | 32.9 s | **26.0%**（中位 25.6%） | 2.28 s，**5.1%** |
| `cmp-sub`（子进程，摸底现状） | 6（5） | 27.7 s | 10.5 s | 62.1% | 15.4 s，55.7% |

- 非求解 = 一局墙钟 − 求解调用时间合计。战斗内的非求解只占 5% 左右；剩下的 14~21%（每局约 0.3 s）是摸底的局外流程：开局 50~90 ms（首局含 JIT 约 170 ms），每次「静默判定」有约 4 ms 的地板（连续 4 次空泵，摸底文档第 5 节），进房、事件、奖励、战后各要判一次或几次。按约定本轮不改局外流程；`plan/step1-plan` 第 1 节「非求解开销 ≤ 10%」要靠正式外壳去掉静默地板（例如按事件驱动判断就绪，而不是空泵计数）。
- 这里普通战也用生产档，而且第一幕普通战很快，求解占比偏低；Step 1 验收时普通战用极速档（中位约 105 ms），比例还要再算。
- `mem-notrim` 的第一场含故障注入的 6 次额外求解（约 0.1 s），算在非求解里。

## 7. 连跑内存（第 5 条）

同一进程连续打 215 场（36 局，6 个种子轮 6 遍，种子加后缀 `-r2` … `-r6`），每场后记托管堆（不 GC）与进程常驻集（`Process.WorkingSet64`，macOS 上是常驻集），每 10 场强制全量 GC 后再记一次托管堆。两次：不 trim（带故障注入），每 10 场 `trim` 一次。

| 量 | 不 trim（`mem-notrim`） | 每 10 场 trim（`mem-trim10`） |
|---|---|---|
| 宿主启动后常驻集 | 145 MB | 145 MB |
| 第 1 / 10 / 25 / 50 场 | 174 / 280 / 300 / 338 MB | 173 / 279 / 242 / 306 MB |
| 第 100 / 150 / 200 / 215 场 | 298 / 317 / 323 / 323 MB | 305 / 286 / 304 / 302 MB |
| 前 50 场均值 / 最大 | 297 / 339 MB | 271 / 306 MB |
| 后 50 场均值 / 最大 | 320 / 330 MB | 294 / 307 MB |
| 第 51 场起常驻集斜率 | +0.09 MB / 场 | −0.015 MB / 场 |
| 托管堆（全量 GC 后）第 10 / 50 / 110 / 170 / 210 场 | 40.1 / 42.4 / 42.4 / 42.8 / 42.6 MB | 40.0 / 42.5 / 42.4 / 42.9 / 44.7 MB |
| 托管堆斜率（第 50 场起） | 0.002 MB / 场 | 0.005 MB / 场 |
| trim | — | 21 次，每次释放 1 套；trim 后常驻集当场降 5~10 MB |
| 句柄统计（结束时） | solves 221、panics 1、pooledResourceSets 1 | solves 215、trims 21、pooledResourceSets 1 |

- **不增长**：托管堆平稳在 40~45 MB；常驻集前几十场随生产档的资源块与 JIT 爬升到 300 MB 上下，之后在 290~340 MB 之间来回，没有趋势。不 trim 比 trim 高约 20~25 MB，trim 后下一场又会把资源块分配回来（macOS 分配器不立刻还页，同 `reference/ffi-resident-handle` 第 9 节）。
- 常驻集比常驻句柄文档里的 90 MB 高：其中约 145 MB 是 .NET 运行时 + 真游戏程序集 + 宿主；生产档（束宽 96、节点 15 万）的资源块比文档测的极速档（束宽 24、节点 5 千）大。
- 泄漏的排查经过（第一版两次连跑托管堆 42 → 98 MB，两种 trim 设置一模一样，说明不在 Rust 侧）：静态集合普查（`--static-census`）没有增长；40 局 × 3 个房间的对照实验——全子进程平、只换进程内回放基本平、只换进程内求解就涨；同一场多解 3 次不多涨（不是每次调用泄漏）；弱引用探针显示响应对象本身都被回收——最后定位到第 3.2 节说的 `JsonValue` 克隆挂住整份 `JsonDocument`、记录又被一个静态列表长期持有。修正后同一实验平、两次连跑平。

## 8. panic 与「不支持」（第 5 条）

第一场战斗抓到根之后、正式求解之前（`--fault-test`，实测，两次运行结果相同）：

| 步骤 | 结果 |
|---|---|
| 正式请求 A | `Won`，展开 1021 节点 |
| 同一请求加 `debugInjectPanic: true` | `InternalError` / `rust_kernel_panic` / `Rust combat kernel panicked: debugInjectPanic: injected panic inside search`，`requestId` 原样带回；返回码 0，宿主进程照常 |
| 句柄信息 | `panics: 1`、`pooledResourceSets: 0`（panic 后句柄回到刚建状态） |
| 再发请求 A | `Won`，与第一次**逐字相同**（去掉计时字段与 `requestId`） |
| 根里加一件不认识的遗物 `RELIC.NOT_A_REAL_RELIC` | `Unsupported` / `unsupported` / `unsupported Relic: RELIC.NOT_A_REAL_RELIC` |
| 请求顶层加不认识的键 | `InvalidRequest` / `invalid_request_json` |
| 最后再发请求 A | 逐字相同；之后这个句柄接着打完 215 场，0 次异常 |

Rust 的 panic 钩子会往标准错误打一行 panic 信息（写进 host.log），不影响结果。

## 9. 对 `sts2-ffi` 的改动

只**新增**，不改任何已有入口、不改常驻句柄、不升任何 ABI 版本：

1. `src/route_trace.rs`：两个新导出 `sts2_rs_route_trace`、`sts2_rs_route_trace_version`（全部包 `catch_unwind`），以及 `derived_costs`、`compact_response` 两个公开函数。复用 `lib.rs` 里已有的 `apply_oracle_action` / `export_oracle_response` / `error_response` / `import_error_response` / `check_import_pools`。
2. `src/lib.rs`：加 `pub mod route_trace;`。
3. `tests/route_trace.rs`：两条测试。

为什么要加：第 4.1 节——现有 C ABI 要么每步从根重放（平方），要么链式导入（终局摘要基线被重置）。加在常驻句柄上也可以（多一个 `returnStepTrace` 字段），但那会改常驻入口的请求 / 响应形状、按约定要升 `RESIDENT_ABI_VERSION`；独立入口不占句柄、能回放任何来源的路线（缓存的、子进程解的），所以选了独立入口。`cargo test --release -j 3 -p sts2-ffi` 全部通过（实测：单元 1、ffi_smoke 9、resident 9、resident_memory 1、route_trace 2、terminal_summary 12）。

## 10. 希望对共用文件做、但没有动的改动

1. **`tools/lockstep-host/RouteReplay.cs`**：`RunRustRouteStep` 的窗口逻辑被我在 `RustRouteStepFromTrace` 里照抄了一份（只把 `CallStep` 换成从 trace 取）。最好把「取第 w 个响应」抽成一个委托参数，两边共用一份；否则对拍器以后改窗口逻辑，外壳要同步改。摸底文档第 8 节建议的 `RouteExecutor` 拆分同样适用。
2. **`tools/laplace-host-spike/`**：`RunShell` 直接持有具体类型 `SpikeCombat`、`SpikeCombat.FightCurrent` 不是虚方法，没有接缝，只能用 Harmony 改道 `SpikeFight`。正式外壳应给战斗一个接口（`ICombatDriver`）。
3. **摸底的事件策略**（`RunShell.DoEventOption` 永远选第一个未锁选项）会走到死亡：实测 `TABLET_OF_TRUTH`（「解读」反复扣最大生命，一局扣到 1/1）、`ABYSSAL_BATHS`、`ENDLESS_CONVEYOR` 反复选、`BRAIN_LEECH` / `PUNCH_OFF` 在低血时选。我在本目录用 Harmony 前缀加了中止规则（见第 11 节第 2 条）；这条应该放进外壳的局外策略本身。
4. **`sts2-cli/src/step_host.rs` 的 `derived_costs`** 被照抄进 `sts2-ffi`（`sts2-cli` 依赖 `sts2-ffi`，反过来不行）。可以让 `sts2-cli` 改用 `sts2_combat_rs::route_trace::derived_costs`，去掉重复。
5. **`tools/laplace-host-spike/run.sh`**：运行结束后没有再查游戏进程。本目录的 `run.sh` 加了结束时的检查（游戏在跑就提示差异可能来自游戏本体）。
6. **`reference/ffi-resident-handle.md` 第 10、11 节**写着声明「没有编译或运行」，现在已经在 C# 里编译运行过，可以更新。

## 11. 已知边界

1. **本轮实际出现过两局走到死亡**（防死规则加上之前的第一次 215 场连跑，`mem-notrim-v0-deaths`）：`SILENT-MEM2` 与 `DEFECT-MEM3-r6` 在事件里连选 12 次后生命归零，`FinishRoom` 返回「整局结束」。两次都不在战斗里；那次运行前后存档目录、mods 目录、模组用户目录比对**无差异**，运行前后没有游戏本体进程。之后加了防死规则重跑，后续运行都没有再死。
2. **防死规则**（`RunGuards.cs`）：将要选的事件选项不是「继续」类，且这个事件已经选过 3 次或当前生命低于最大生命的 40% 时，抛异常中止这一局（照常清掉、开下一局）。战斗里：求解器自称败局时不回放、直接中止这一局；回放没走完（映射失败等）也中止这一局。所以「回放发散后从当前状态重解」本轮没有做（Step 1 第 6 节的发散处理留给后面）。本轮 463 场里没有发散。
3. 每局最多 12 个房间，到不了第一幕首领；首领房、换幕、第二幕以后都没有经过进程内闭环（首领房的策略选择逻辑在代码里，没跑到）。
4. 摸底局外流程里 `PUNCH_OFF` 事件的 `Nab` 选项会抛空引用（`[ERROR] … PunchOff.Nab`，3~4 次 / 215 场），由游戏的 `TaskHelper.LogTaskExceptions` 记下、流程照常继续。是摸底局外流程没接这个事件的界面依赖，与战斗无关，没有处理。
5. `TurnSetup`（开战就停在选择上的根）的路线：`route_trace` 与 `step-host` 一样不认识，回放会停在第一步（`rust_route_broken`）。本轮没遇到。
6. 宿主只在失败时把根状态与路线写盘（`work/…/fight-NNN/`）；正常场次只写 `combats.jsonl` 一行。`--keep-files` 可以都留。
7. 守门语料 `s4026-high-risk-f040` 在束宽 24 / 节点 5 千下，常驻求解报 `route_replay_mismatch`（搜索自称掉血 21、回放 18）。是求解器在小预算下的问题，与本轮改动无关，测试里没选这根；没有深查。
8. 求解器跨进程展开节点数不确定（第 5 节），对拍或缓存时若按节点数判同会误报；按路线判同没问题。

## 12. 没有验证的东西

- 并行度 > 1、多句柄、多线程同时求解（本轮全部单线程、一个句柄）。
- 首领房、换幕、第二幕以后、死亡 / 通关分支（按约定不跑）。
- 回放发散后的重解接回（本轮一旦发散就中止这一局；也没有遇到发散）。
- 极速档（`fast-normal.json`）下的耗时与非求解占比（本轮全部生产档）。
- 储君、死灵缚者、FOOL（只跑了铁甲战士 / 静默猎手 / 故障机器人）。
- 连跑只到 215 场（36 局）；Step 1 要求的 100 局以上没有跑。
- 内存读数只在 macOS 上（`WorkingSet64`）；Linux / Windows 上的加载（`.so` / `.dll`）没有试。
- 空闲机器上的耗时（全部有负载）。
- 正式游戏（本轮全部是离线宿主，没有任何实机或联机验证）。

## 13. 运行记录

共 24 次，全部经 `tools/laplace-host/run.sh`，运行前 `pgrep -x "Slay the Spire 2"` 无游戏进程，运行后也无；每次存档目录 5308 项、mods 目录 503 项、模组用户目录 75 项前后**无差异**。产物在 `target/laplace-host/<标签>/`（`summary.json`、`combats.jsonl`、`runs.jsonl`、`memory.jsonl`、`host.log`）。

| 标签 | 做什么 | 场次 |
|---|---|---|
| `smoke1` | 第一次闭环 + 故障注入（全量 trace） | 7 |
| `cmp-inproc` / `cmp-sub`（最早一对，路线指纹未规范化，已删） | 第一遍对照 | 38 / 38 |
| `cmp-inproc-v1` / `cmp-sub-v1` | 第一版对照 | 38 / 38 |
| `mem-notrim-v0-deaths` | 第一次连跑，出现两局死亡（第 11 节第 1 条） | 213 |
| `mem-notrim-v1-jsonleak` / `mem-trim10-v1-jsonleak` | 加防死规则后的连跑，托管堆泄漏（第 7 节） | 215 / 215 |
| `census`（两次因原生陷阱 97 退出、一次成功）、`leak-*`（9 次） | 泄漏排查 | — |
| `mem-notrim` / `mem-trim10` | 最终连跑 | 215 / 215 |
| `cmp-inproc` / `cmp-sub` | 最终对照 | 33 / 33 |

`census` 的两次 97 退出是普查读静态字段时触发了界面类的静态构造、打到 Godot 原生层被陷阱拦下（设计如此），与存档无关；之后改成跳过静态构造里直接碰 Godot 的类型。

## 14. 复现

```bash
set -o pipefail
cargo build --release -j 3 -p sts2-ffi -p sts2-cli
cargo test --release -j 3 -p sts2-ffi
dotnet build tools/laplace-host/LaplaceHost.csproj -c Release
R=$PWD
RUNS=IRONCLAD:LAPLACE1,SILENT:LAPLACE2,DEFECT:LAPLACE3,IRONCLAD:LAPLACE4,SILENT:LAPLACE5,DEFECT:LAPLACE6
# 进程内（常驻句柄 + route_trace）
tools/laplace-host/run.sh cmp-inproc --runs $RUNS --rooms 12 --solve inproc --replay inproc \
  --lib $R/target/release/libsts2_combat_rs.dylib --repo $R --out $R/target/laplace-host/cmp-inproc
# 子进程（摸底现状：sts2 bench + 每步 sts2 step-host）
tools/laplace-host/run.sh cmp-sub --runs $RUNS --rooms 12 --solve sub --replay sub \
  --sts2 $R/target/release/sts2 --repo $R --out $R/target/laplace-host/cmp-sub
python3 -I tools/laplace-host/compare_runs.py target/laplace-host/cmp-sub target/laplace-host/cmp-inproc
# 连跑 210 场以上（不 trim + 故障注入 / 每 10 场 trim）
RUNS=IRONCLAD:MEM1,SILENT:MEM2,DEFECT:MEM3,IRONCLAD:MEM4,SILENT:MEM5,DEFECT:MEM6
tools/laplace-host/run.sh mem-notrim --runs $RUNS --min-combats 210 --rooms 12 \
  --lib $R/target/release/libsts2_combat_rs.dylib --repo $R --fault-test --out $R/target/laplace-host/mem-notrim
tools/laplace-host/run.sh mem-trim10 --runs $RUNS --min-combats 210 --rooms 12 \
  --lib $R/target/release/libsts2_combat_rs.dylib --repo $R --trim-every 10 --out $R/target/laplace-host/mem-trim10
```

宿主其它参数见 `LaplaceHostProgram.cs` 顶部注释（`--dop`、`--gc-every`、`--gc-per-run`、`--static-census`、`--keep-files`、`--trace-full`、`--handle-config`）。
