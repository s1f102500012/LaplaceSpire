# 并行重解：守时间预算的一等功能、游戏内入口默认带上、多开局候选（2026-12-01）

分支 `search/parallel-refine`。主要改动在 `sts2-cli`（`src/refine.rs`、`src/solve_host.rs`、`src/bench.rs`、`src/main.rs`）；
`sts2-search` 只加了一个只读导出口（`src/opening_export.rs` + `coordinator.rs` 里一处钩子）；`sts2-ffi` 没改。

## 1. 结论

- **并行重解做成了一等功能**：`sts2 solve` / `bench` 加 `--refine-mode parallel`（默认仍是串行，`--refine-turns` 含义不变）；分轮语义，
  每路单线程时结果与线程调度无关、逐字可复现（调试集 290 根逐根核对：主求解与第 1 轮第 1 路和独立进程里的串行结果 0 处不同）；
  接入 `--total-ms` 的总预算与硬停，时间逻辑有注入时钟的单元测试。
- **同样重解 3 回合，并行不差于串行**：只沿主路线 3 路（`p3`）对串行（`clone1-r3`）逐根好 8 / 差 2 / 同 280，三份语料 v2 合计 +8.60，
  遗憾 183.75 → 176.95，濒死局同为 40 胜；关键路径节点（延迟代理）是串行全部节点的 74%（35.16M / 47.67M），总节点 +7.6%。
- **第 4 路解备选开局最划算，定为并行版的默认形态**（外部评审 / 协调者的提议，`--refine-mode parallel` 默认 4 路 = 第 1~3 回合末 + 1 个备选开局）：
  调试集遗憾 **153.00**（29 根），对串行好 21 / 差 4、v2 合计 +96.90，对只沿主路线 3 路 +88.30；濒死局 **42** 胜（串行 40）；
  关键路径只比 3 路多 3.6%（36.44M）。对照「4 路都沿主路线（第 1~4 回合末）」只有 168.25、41 胜。K=2（两个备选开局）在三份语料上与 K=1 几乎相同（+4.50），节点 +16%。
- **游戏内入口 `sts2 solve-host` 默认带上重解**：请求带时间预算时「主求解 + 并行重解 3 回合」（只沿主路线 3 路——宿主入口拼不了备选开局的轨迹），
  每次求解都原样交给宿主入口，`sts2-ffi` 不改；`--no-refine` 与旧行为逐字相同。
- **内存**：单次求解的大头是打包局面（节点数 × 局面大小），按节点上限封顶；同时求解的峰值随路数线性增长，15 万节点下 4 路最坏 1.7 GB。
  进程内并发上限定为 4 路；批跑时 `--jobs` × 路数 ≤ 6。
- 没做：按时间计的同时间对比（命令见第 8 节）、保留集（按协调者安排这次不跑）、宿主接口（`sts2-ffi`）带重解（第 6 节写了要改什么与风险）。

## 2. 内存实测与并发上限

### 2.1 单次求解的内存花在哪、什么时候释放

- **大头是打包后的局面**：每个展开的节点把整份局面打包存进状态竞技场（`MainStateArena` / 各工作线程的 `LocalStateSlab`），
  大小 ≈ 这一趟的节点数 × 平均打包字节数。实测最占内存的根（恢复语料 `q001-q07-necrobinder-aeonglass-boss`，生产配置、15 万节点）
  `avgPackedStateBytes` = 1721 B、主求解 185 652 节点 → 约 320 MB，进程峰值 453 MB（节点本身 `SearchNode` ≤ 160 B，约 30 MB）。
- **置换表不是大头**：同一根把 `transpositionEntryLimit` 从 100 万改成 10 万 / 300 万，峰值 455 / 447 MB（差别在噪声里）。
  置换表槽 64 B，按需增长，15 万节点下远没到上限。
- **按节点上限封顶**：竞技场按「一趟」的节点数长，束宽组合的各趟顺序跑、共用同一套资源（每趟开头清空、保留容量），所以单次求解的峰值
  ≈ 最大一趟的节点数 × 局面大小。**每一路的资源上限就是节点上限**（`maxNodes`），不需要另设。
- **求解结束后不立即还给系统，而是进池复用**：`sts2-search` 的 `PASS_RESOURCE_POOL`（`coordinator.rs` 约 679 行）在求解结束时把整套
  资源（竞技场、置换表、缓存）清空内容、保留容量放回池里，池最多留 2 套；下一次求解直接取用。所以两次求解之间**已经在复用分配**，
  串行重解时进程常驻会停在「最大的那次」的水平；同时跑 N 路时第 3、4 套用完即释放。
- **复用不影响结果**：取用时内容全部重置；实测并行重解里（3 路同时跑、取到哪套资源取决于线程时序）主求解与第 1 轮第 1 路
  在调试集 290 根上与单独进程里的串行结果逐根逐字相同（第 4.2 节）。

### 2.2 同时求解的峰值常驻内存（实测）

同一根复制 J 份放进一个 `sts2 bench --jobs J --dop 1` 进程同时求解（最坏情形：J 路都是最大的根），`/usr/bin/time -l` 的峰值常驻（MB）。
根取自三份语料 + 濒死局 `clone1-r0` 里峰值常驻最大的 3 根与节点数最大的 3 根；生产配置、15 万节点、不限时
（恢复 / 守门根没合并旁置策略，节点数与评测略有出入，不影响内存结论）。

| 根 | 单解节点 | J=1 | J=2 | J=3 | J=4 | 串行重解 3 回合 | 并行重解 3 回合（3 路） |
|---|---|---|---|---|---|---|---|
| 恢复 `q001-q07-necrobinder-aeonglass-boss` | 185 652 | 438 | 859 | 1 225 | 1 670 | 740 | 1 460 |
| 守门 `s7003-all-f027` | 385 462 | 344 | 675 | 999 | 1 294 | 503 | 1 062 |
| 濒死 `s7001-sweep-f020-hp77` | 423 943 | 341 | 666 | 992 | 1 269 | 334 | 909 |
| 守门 `s4026-sweep-f019` | 671 675 | 231 | 436 | 658 | 873 | 230 | 471 |
| 濒死 `s4026-high-risk-f040-hp9` | 713 251 | 195 | 381 | 567 | 753 | 215 | 484 |
| 社区 `q013-o060-regent-queen-boss` | 85 672 | 258 | 510 | 756 | 1 007 | 265 | 634 |

（节点数是束宽组合各趟之和，单趟不超过 15 万。）峰值随并发数**线性**增长，每路约等于单解峰值；4 路最坏 1.7 GB。

### 2.3 定下的上限

- 进程内同时求解的路数上限 **4**（`refine::MAX_LANES`，`--refine-lanes` 超过报错）；命令行并行版默认 **4**（第 1~3 回合末 + 1 个备选开局，第 5 节），`solve-host` 用 3（只沿主路线）。
- 15 万节点下每路最坏约 0.45–0.75 GB，4 路最坏约 3 GB，24 GB 的机器上安全。**节点上限放大时按比例算**：200 万节点的配置单路可到数 GB
  （`README` 里 `--jobs` 那条的旧经验），那时路数要降到 1–2。
- 批跑时 `batch_bench.py --jobs` × 路数 ≤ 6（3 路用 `--jobs 2`，4 路用 `--jobs 1`）。

## 3. 并行重解的语义与可复现性

### 3.1 语义（`refine::solve_core_par`）

串行版（原样保留，`--refine-mode serial` 为默认）：第 t 次重解从「当前最好路线」的第 t 回合末出发，前一次被采纳会改变后面的出发点。

并行版（`--refine-mode parallel`），分轮：

1. **第 1 轮**：从主求解路线的第 1…N 回合末各自独立重解（同时跑），每条候选「前缀 + 新后缀」从根进程内回放、按 v2 口径打分；
   取**严格**比主路线好的候选里最好的一个（并列取出发回合最早的），没有就结束。
2. **第 2 轮**（只在第 1 轮采纳了从第 t* 回合末出发的候选时）：从新路线的第 t*+1…N 回合末同时重解（第 1…t* 回合末的局面与上一轮相同，
   已经解过）；以此类推，直到某一轮没有采纳或没有出发点。最多 N 轮、最多 N(N+1)/2 次求解。
3. **多开局候选**（`--refine-openings K`，并行时默认 1）：第 1 轮另加 K 路，各从一个与主路线第 1 回合末**不是同一局面**的备选第 1 回合末出发
   （第 5 节）；被采纳时视同「从第 1 回合末出发」，第 2 轮从第 2 回合末起。

第 1 轮第 1 路与串行版第 1 次重解是同一个求解（同一局面、同一策略），所以并行版在第 1 轮就覆盖了串行版的第 1 步；
之后两者可能分叉（串行版接着从「采纳后」的路线往下，并行版第 1 轮同时看了第 2、3 回合末出发的候选）。

### 3.2 可复现

每一路的求解只依赖出发局面与策略；一轮的结果按出发回合（开局候选排在后面）排好序再挑，所以**每路并行度固定（默认 1）时，整体结果与
线程调度无关、逐字可复现**。验证：

- 单元测试：1 路与 3 路（开局候选时 1 路与 4 路）逐字相同；重跑逐字相同；第 1 轮第 1 路与串行第 1 次逐字相同
  （`refine::tests::parallel_refine_is_schedule_independent_and_consistent_with_serial`、`opening_candidates_are_read_only_and_schedule_independent`）。
- 调试集 290 根（三份语料 + 濒死局，进程内 3 路同时跑、两个进程并发）：主求解的节点数与 v2、第 1 轮第 1 路的节点数 / 候选值 / 前缀长度，
  与独立进程里的 `clone1-r0` / `clone1-r3` 逐根比较，**0 处不同**（276 根有第 1 轮第 1 路）。
- 记录里 `refine.mode = parallel`、每步 `round` / `turn` / `kind`、`refine.rounds`、`criticalPathNodes`、`lanes`、`laneDop`；
  串行版输出不变（这些字段不写）。

### 3.3 线程分配（参数与默认）

| 参数 | 默认 | 说明 |
|---|---|---|
| 主求解并行度 | 策略里的 `maxDegreeOfParallelism`（评测 `--dop 1`，游戏内 4） | 主求解不变 |
| `--refine-lanes` | 4（上限 4；`solve-host` 为 3） | 同时跑的重解路数 |
| `--refine-openings` | 1（并行时；0 = 只沿主路线） | 多开局候选个数 |
| `--refine-lane-dop` | 1 | 每路并行度；大于 1 时那一路本身不保证逐字可复现（`known-issues` 的并行缓存问题） |

理由：机器 6 个快核、求解用 4 线程。主求解阶段 4 线程；重解阶段 4 路 × 1 线程（与主求解同样的线程数），第 1 轮的墙钟约等于最长的一路。每路 1 线程既保证可复现，
也避开单次搜索并行度 > 1 时的效率损失；4 路比 6 核少，给系统与同机任务留余量。第 4 路给备选开局还是第 4 回合末的比较见第 5 节。

### 3.4 关键路径节点数

延迟的粗略代理：主求解节点 + 每一轮「任务依次交给最早空出的一路、按节点数计耗时」的结束时刻（任务数不超过路数时就是节点最多的那一路）。
串行版的关键路径就是全部节点之和。

## 4. 守时间预算

`refine::solve_budgeted_with` / `solve_budgeted_par_with`（`sts2 solve --total-ms B --refine-mode parallel`）：

- 主求解先用 `B × main_share`（默认 0.7；不重解时拿满）。
- 每一轮开始时，剩余时间不足 20 ms 不再开始；这一轮之后可能还有轮次（这一轮不止一个出发点）时拿剩余的 0.75（`PAR_FIRST_ROUND_SHARE`，
  未按时间调过），否则拿满。**同一轮的各路同时跑，每路都拿这个软预算**（串行版是把剩余时间均分给剩下的几次）。
- 到 `B + grace` 时看门狗置取消标志，所有路一起收到取消、交回各自手里最好的路线，照常挑；不会比主求解差。
- 单元测试用可注入的钟（不睡眠）：`budgeted_parallel_refine_splits_time_by_round`（各段软预算、每轮墙钟、停止原因 done / deadline / hardStop）、
  `round_budget_arithmetic`；`tiny_real_budget_parallel_returns_replayable_route` 用 1 ms 真预算做功能性检查（不断言耗时）。

## 5. 多开局候选

**取法**（`sts2-search/src/opening_export.rs`，只读）：在 `opening_export::capture` 里求解时，每一趟不带固定前缀的束搜索在第 1 回合边界最终截断
（`pruneTurn`）之后，把保留下来进入第 2 回合的束逐个记下（从根到这个节点的动作序列 + 回合边界分 `effective_turn_boundary_score`）。
关着时钩子只读一次原子数，不改任何搜索状态与决策。CLI 侧（`refine::pick_openings`）把各趟记下的局面从根回放到第 1 回合末，
按与出牌次序无关的局面（`packer::hash_order_free_key`）去重（同局面留分数高的），去掉与主路线第 1 回合末同局面的，按分数从高到低取前 K 个。
K=1 就是「主求解在第 1 回合末排第 2、且与主路线不同局面的那个备选开局」。

**验证导出不影响搜索**：单元测试比对开 / 关导出时主求解的动作与节点逐字相同；调试集上 `p3o1` 的主求解与 `clone1-r0` 逐根逐字相同（第 3.2 节的核对同样覆盖 `p3o1`、`p4`）。

**结果**（调试集，K 为备选开局个数；与 4 路都沿主路线对比）：

| 配置 | 路数 | 三份遗憾（根） | 濒死局胜 | 总节点（三份） | 关键路径（三份） |
|---|---|---|---|---|---|
| 只沿主路线，第 1~3 回合末（`p3`） | 3 | 176.95（33） | 40 | 51.27M | 35.16M |
| + 1 个备选开局（`p3o1`，K=1） | 4 | **153.00（29）** | **42** | 61.47M | 36.44M |
| + 2 个备选开局（`p3o2`，K=2） | 4（5 个任务） | 153.00（29） | 未测 | 71.51M | 40.23M |
| 4 路都沿主路线，第 1~4 回合末（`p4`） | 4 | 168.25（33） | 41 | 57.05M | 35.26M |

- K=1 相对 `p3`：逐根好 14 / 差 4，三份语料 v2 合计 +88.30，节点 +20%、关键路径 +3.6%。290 根里 276 根有可用的备选开局，备选开局被采纳 18 根。
  差的 4 根是分轮路径不同造成的（采纳了开局候选后第 2 轮从第 2 回合末起，不再从原路线的第 2、3 回合末出发）。
- K=2 相对 K=1：三份语料逐根好 2 / 差 0，v2 合计 +4.50，节点再 +16%，第 1 轮 5 个任务 4 路排不下，关键路径 +10%。不值。
- `p4` 相对 K=1：好 13 / 差 14，v2 合计 −74.60。第 4 回合末的重解远不如换一个开局。
- 定的默认：`--refine-mode parallel` 时 4 路、K=1（`DEFAULT_LANES` / `DEFAULT_OPENINGS`）；`--refine-openings 0 --refine-lanes 3` 是只沿主路线的形态。
- `solve-host` 这次不带开局候选：备选开局的前缀是搜索内部的动作序列，没有宿主轨迹（`HostActionTraceDto`）可拼；要带上需要一个「任意动作序列 → 宿主轨迹」的生成器
  （`sts2-ffi` 的 `replay_solution_trace` 不对外，CLI 里重写一份要与之逐字对齐），列为下一步。

## 6. 默认入口的变化

- `sts2 solve` / `sts2 bench`：不变。`--refine-turns N` 含义不变（串行）；新增 `--refine-mode serial|parallel`（默认 serial；parallel 时默认 4 路、1 个备选开局）、
  `--refine-lanes`、`--refine-lane-dop`、`--refine-openings`（串行下给这两个报错）。评测命令不受影响。并行时 bench 结果顶层另写 `refineParallel`。
- **`sts2 solve-host`（游戏内入口）**：请求带时间预算（`max(policy.softTimeBudgetMilliseconds, searchBudgetMilliseconds) > 0`，游戏内总是有）时
  默认「主求解 + 并行重解 3 回合」（3 路、每路并行度 1，共用请求的预算，主求解占 0.7，硬停 B + max(50, B/10)）。`--no-refine` 与旧行为逐字相同
  （单元测试比对）。做法（`sts2-ffi` 不改）：
  - 每一次求解都原样交给宿主入口 `solve_in_combat_host_v1_json`：主求解用原请求（只改软预算）；一路重解把中途局面用 `export_live_state`
    导出成请求的 `liveState`、预算改成这一轮的份额、`maxDegreeOfParallelism` 改成每路并行度；策略映射、导入、搜索、轨迹回放都是游戏内同一份代码。
  - 宿主轨迹用 `teacher-convert` 的转换器转回 Rust 动作，候选从**原根**进程内回放按 v2 打分（计价策略同评测裁判：默认策略 + 请求的
    `isNonFinalAct3Boss`）；回放与宿主声称不一致（例如中途局面导出 / 导入有损）的候选不采纳。
  - 采纳时响应的 `actions` / `turnOutcomes` / `potionUses` 由前缀那段的宿主轨迹与后缀那一路的宿主轨迹在回合开头切开拼接；`terminal` 取后缀那一路的，
    相对根的累计量（累计掉血、回血、本场预计掉血、洗牌次数）按进程内回放到终局的状态改正；`expandedNodes` 等计数为合计。
  - 主求解失败 / 被取消 / 超时 / 能力缺失，或轨迹转换失败时，原样交回主求解的宿主响应。
  - 标准错误另打一行 `refine=parallel ... criticalPathNodes=... stoppedBy=...`，`--refine-json F` 写重解记录。
  - 单元测试：恢复语料 4 个请求（小节点上限、大预算，结果确定）上响应 `Succeeded`、拼出的轨迹从原根转换回放通过且就是最终路线、
    不比主求解差、节点为合计、终局生命 / 累计掉血与回放一致、回合结果按回合递增；其中至少一根采纳了重解（拼接路径测到）；
    内核不支持的请求（`q001-q02`）原样交回 `CapabilityMiss`。
  - 不支持：多开局候选（备选开局的前缀没有宿主轨迹可拼）、串行重解。
- **宿主接口（`sts2-ffi`）也带上要改什么**：在 `host_wire.rs` 里把「轨迹回放 → `HostResultDto`」（`replay_solution_trace`）对任意动作序列开放，
  在 `solve_in_combat_host_v1_json` 里主求解之后按同样的分轮逻辑并发调 `SearchEngine`（策略直接用 `map_policy` 的结果，不必经导出 / 导入），
  最后对最终路线整条回放出轨迹。风险：① 改的是上游原样拷贝的包，和上游同步时要重放；② 取消令牌 / 进度回调的语义要扩到多路
  （进度里的「当前最好」要在多路之间合并）；③ 游戏内内存：4 线程主求解 + 3 路重解同时驻留 3–4 份搜索资源，15 万节点下约 1.5–3 GB，
  节点上限调高时要按比例降路数；④ `overallTimeoutMilliseconds` 的 5 秒余量要覆盖到重解的收尾与回放。这次只做到 `solve-host`。

## 7. 前后数字（节点截断、每路 `--dop 1`、不限时）

调试集（社区 36 + 恢复 34 + 守门 176 = 246 根，相对各自参照表，口径同 `eval/reference-table-v3` 第 5 节；濒死局调试集 44 根只看胜场）。
① ② 是 `eval/reference-table-v3` 已有的 `clone1-r0` / `clone1-r3`，③ ④ 本次跑（`target/prefine/`）。

| 配置 | 三份遗憾（根） | 普通 | 精英 | 首领 | 胜 / 246 | v2 合计 | 节点合计 | 关键路径节点 | 濒死局胜 / 44 |
|---|---|---|---|---|---|---|---|---|---|
| ① 单次搜索 | 420.40（71） | 94.0 | 207.0 | 119.40 | 229 | 12 381.90 | 19.54M | 19.54M | 33 |
| ② 串行重解 3 回合（现状） | 183.75（36） | 47.0 | 72.0 | 64.75 | 229 | 12 618.55 | 47.67M | 47.67M | 40 |
| ③ 并行重解 3 回合（3 路，只沿主路线） | 176.95（33） | 46.0 | 68.0 | 62.95 | 229 | 12 627.15 | 51.27M | 35.16M | 40 |
| ④ 并行 + 1 个备选开局（4 路，默认形态） | **153.00（29）** | 40.0 | 59.0 | 54.00 | 230 | 12 715.45 | 61.47M | 36.44M | **42** |

分栏（遗憾）：社区 ② 8.15 / ③ 6.35 / ④ 6.35；恢复 15.55 / 15.55 / 13.60；守门 160.05 / 155.05 / 133.05。

逐根对比（v2，胜负优先；含濒死局，共 290 根）：

| 对比 | 好 | 差 | 同 | 三份语料 v2 合计差 |
|---|---|---|---|---|
| ③ 对 ② | 8 | 2 | 280 | +8.60 |
| ④ 对 ② | 21 | 4 | 265 | +96.90 |
| ④ 对 ③ | 14 | 4 | 272 | +88.30 |

「关键路径节点」对串行就是全部节点；对并行是主求解 + 每轮按路数排队后的最长一路（第 3.4 节）。按它粗估，同样的重解，并行版的墙钟约为串行的 3/4
（③ 35.16M / ② 47.67M；去掉主求解后重解部分约 15.6M 对 28.1M，即 56%）。主求解本身仍占大头，所以时间受限时收益要靠重扫主求解比例（第 8 节）。

保留集：按协调者安排这次不跑（留给之后一批改动一起验）。

## 8. 同时间对比怎么跑（交给协调者，机器空闲时）

对拍器新增配置（`tools/lockstep-host/TimedVersusRunner.cs`）：

- `rust-prefine`：`sts2 solve --total-ms B --refine-turns 3 --refine-mode parallel --refine-lanes L --refine-openings K --main-share X`
  （对拍器参数同名：`--refine-lanes` 默认 4、`--refine-openings` 默认 1、`--main-share` 默认 0.7）；
- `rust-host`：现在是 `solve-host` 的默认（主求解 + 并行重解 3 回合，传 `--refine-turns` / `--refine-lanes`（取对拍器的 `--host-refine-lanes`，默认 3）/ `--main-share` / `--grace-ms`）；
- `rust-host-single`：`solve-host --no-refine`（旧的 `rust-host`）。
- 结果行另记 `refineRounds`、`criticalPathNodes`；`timed_versus.py report` 认这些配置名。

（对拍器的 C# 改动这次没有编译验证：编译要引用游戏程序集，没碰游戏目录。）

恢复语料（守门语料把 `--bundles ... --only $TAGS` 换成 `--gatekeeper $PWD/tools/lockstep-host/gatekeeper-sample-60.txt`、`--out` 换目录）：

```bash
TAGS=$(python3 -I tools/lockstep-host/timed_versus.py restored-tags)
COMMON="--timed-versus --sts2 $PWD/target/release/sts2 --bundles $PWD/target/restore/bundles --only $TAGS --repeats 3 --dop 4 --policy-dir $PWD/tools/policy-lab/policies"
pgrep -x SlayTheSpire2 || tools/lockstep-host/run.sh timed-prefine ${=COMMON} --budgets-ms 500,3000,30000 --configs cs,rust-refine,rust-prefine,rust-host --out $PWD/target/lockstep/timed-prefine
python3 -I tools/lockstep-host/timed_versus.py report target/lockstep/timed-prefine/results.jsonl --json target/lockstep/timed-prefine/summary.json
```

**主求解比例要重扫**：0.7 是串行重解下扫出来的；并行后重解阶段的墙钟约为串行的 1/3（每路拿满剩余时间，而不是均分），主求解应当可以多占。
建议扫 `--main-share 0.5, 0.7, 0.8, 0.9`（每个值另开一个 `--out`、只跑 `--configs rust-prefine`，与上面的 C# 结果合并报告），
3 秒档与 30 秒档为主；0.5 秒档上重解几乎做不完，可以只跑 0.7 与 0.9。
开局候选的取舍也该在同时间下看一次：`--configs rust-prefine --refine-openings 0 --refine-lanes 3` 对默认的 `--refine-openings 1 --refine-lanes 4`。
`PAR_FIRST_ROUND_SHARE`（0.75）是常量，不在命令行上；如需扫，改常量重编。
宿主入口的对照：`--configs cs,rust-host,rust-host-single`。

## 9. 局限

- **没做按时间计的测量**：并行版的墙钟收益只有「关键路径节点」这个代理；单次搜索在并行度 1 与多路同时跑时的每节点耗时会受内存带宽、
  同机负载影响，真实墙钟要协调者的同时间对比来定。`PAR_FIRST_ROUND_SHARE`（0.75）与主求解比例（0.7）都没按时间调过。
- **游戏内入口的中途局面经导出 / 导入，有损**：`LiveStateJson` 不含进程内状态的全部字段（本场历史之类）。抽查守门调试集 20 根：
  从「导出再导入的中途局面」与「进程内的中途局面」各求解一次（同一策略），14 根节点数略有不同（多为个位数到几百个节点）。
  兜底：候选一律从原根进程内回放打分、与宿主声称不一致的不采纳。7 个真实请求的功能性检查里没有出现回放不一致（采纳 6 根，候选全部回放通过），
  但样本小；在宿主入口里带重解（第 6 节）可以绕开导出 / 导入。
- `solve-host` 的重解里搜索回合上限不随前缀扣减（宿主入口按房间类型固定 28 / 40），与 `sts2 solve` 的并行版（扣减）不同；影响是重解的视野比主求解长几回合。
- `solve-host` 拼出的响应里，后缀那段的 `turnOutcomes.potionStrategicCost` 按中途局面的最大生命 / 药水岩石算（宿主入口按「根」算），最大生命在前缀里变过时有偏差；
  `terminal.confidence` / `searchBoundary` 取后缀那一路的搜索。
- 每路并行度大于 1 时那一路不保证逐字可复现（`known-issues` 的两处并行缓存）；默认 1。
- 第 2 轮以后的出发点只取「采纳的那条路线、出发回合之后」的回合末；从采纳路线的更早回合末不再重解（与上一轮同一局面，已经解过）。
  分轮与串行的路径不同，个别根并行版更差（③ 对 ② 差 2 根、④ 对 ③ 差 4 根），合计上不差。
- 内存实测用的是「同一根 J 份副本同时求解」的最坏情形；节点上限放大（例如 200 万）时单路可到数 GB，路数要按比例降，这次没实测。
- K=2 的濒死局、不同分路数（2 路等）、每路并行度 2 等变体**未测**（按协调者要求压缩测量规模）。
- 对拍器（C#）改动没编译验证。

## 复现

```bash
set -o pipefail; cargo build -p sts2-cli --release -j 4 2>&1 | grep -E "^error|Finished"
```

调试集（四份；`c-debug.txt` 等为逗号分隔的根名，取自 `corpus/community/reference.json` / `corpus/restored/reference.json` 的 `split.debug`
与 `corpus/gatekeeper/split.json` 的 `sets.debug`；濒死局取 `target/v3/nd-debug` 全部，生成命令见 `eval/reference-table-v3` 复现节）：

```bash
CFG='p3=PROD --dop 1 --refine-turns 3 --refine-mode parallel'
python3 -I tools/batch_bench.py run --corpus corpus/community/scenarios --only-roots $(cat c-debug.txt) --out-dir target/prefine/community --jobs 2 --timeout 1200 --min-free-gb 4 --quiet --config "$CFG"
python3 -I tools/batch_bench.py run --host-roots target/ref2/hostroots --only-roots $(cat r-debug.txt) --out-dir target/prefine/restored --jobs 2 --timeout 1200 --min-free-gb 4 --quiet --config "$CFG"
python3 -I tools/batch_bench.py run --host-roots target/gk/hostroots --only-roots $(cat g-debug.txt) --out-dir target/prefine/gk --jobs 2 --timeout 1200 --min-free-gb 4 --quiet --config "$CFG"
python3 -I tools/batch_bench.py run --host-roots target/v3/nd-debug --out-dir target/prefine/nd --jobs 2 --timeout 1200 --min-free-gb 4 --quiet --config "$CFG"
```

4 路的配置（`--jobs 1`）：`p3o1=PROD --dop 1 --refine-turns 3 --refine-mode parallel --refine-lanes 4 --refine-openings 1`、
`p4=PROD --dop 1 --refine-turns 4 --refine-mode parallel --refine-lanes 4`、`p3o2=... --refine-lanes 4 --refine-openings 2`。
① ② 用 `eval/reference-table-v3` 已有的 `clone1-r0` / `clone1-r3`（主线 `c53f5e4` 之后搜索行为没变，第 3.2 节逐根核对过主求解）。
遗憾按各语料参照表的 `best.adjustedFinalHpV2` 逐根算（只计正部分），与 `reference_report.py` 同一口径（`clone1-r0` / `clone1-r3` 复算出 420.40 / 183.75，与 `eval/reference-table-v3` 第 5.1 节一致）。

测试：`cargo test --workspace --release -j 4`（413 条，主线 404 条 + 本次 9 条）。
