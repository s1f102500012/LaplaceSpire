# 同时间对比的测量工具（2026-12-01）

问题：同一台机器、同样的墙钟预算与线程数下，原版 C# 求解器与 Rust 求解器（单次搜索 / 含逐回合重解）谁找到的路线更好。设计是第三轮外部评审第 9 条（`docs/EXTERNAL-REVIEW-ROUND3-2026-12-01.md`）：双方 4 线程，三档预算 0.5 / 3 / 30 秒，Rust 报单次与含重解两行（重解算在同一个预算里），C# 先预热 JIT，每根每档 3 次取中位，到时间硬停取手里最好的路线，两边路线放到同一个裁判上按 v2 口径打分。

**这次只备工具、做小样流程验证，没有做正式测量。** 第 5 节的数字只说明流程跑通、预算被遵守，不是结论。正式测量要等机器空闲时由协调者按第 6 节的命令跑。

分支 `tool/timed-versus`。只改了 `sts2-cli`、`tools/lockstep-host/` 与文档；内核五个包没动。

## 1. 现状与差距

### 1.1 现有 `--versus`（`tools/lockstep-host/VersusRunner.cs`，`docs/VERSUS-2026-11-30.md`）

| 项目 | 现有做法 | 与设计的差距 |
|---|---|---|
| 时间预算 | 模组设置「最长求解秒数」`--budget-s T`，整数秒，1..600；C# 走 `MaxCombatSolveSeconds`，Rust 请求的软预算 = T 秒 | 做不了 0.5 秒档 |
| 线程数 | 设置的并行度 `--dop`（默认 4），两边相同 | 符合 |
| 预热 | 无，第一场就计时 | 前几根 C# 是冷 JIT（见 5.3：差 8 倍节点） |
| 重复 | 每根每档 1 次 | 设计要 3 次取中位 |
| Rust 配置 | `rust-prod`（`sts2 solve-host`，生产请求）与 `rust-best`（改束宽 / 节点），都只有单次搜索 | 没有含重解的一行；`solve-host` 本身不支持重解 |
| 硬停 | 无。C# 跑到自己的软预算；Rust 子进程在「整体超时 + 10 秒」后才被杀掉（记 `host_timeout`，没有路线） | 设计要到时间硬停、取手里最好的路线 |
| 裁判 | C# HotKernel：C# 路线取 `SolverResult`，Rust 路线由 `InCombatRustKernelResultMaterializer` 物化（被拒的路线另做自回放） | 不是 v2 口径的裁判 |
| 计分 | `versus_report.py`：折算终局生命 = 终局生命 − 9 × 用药瓶数 | 设计要 v2（终局生命 + 终局药水栏价值 − 开战药水栏价值） |
| 耗时 | C# `TotalSearchElapsed`、Rust `searchElapsedMilliseconds`（内部计时）与外部墙钟；撞时限 = 耗时 ≥ 0.95 × 预算 | 只有单次的数，没有中位 / P95 |
| 落盘 / 续跑 | `results.jsonl` 每次覆盖重写 | 不能断点续跑 |
| 顺序 | 偶数场 C# 在前、奇数场倒序 | 符合（新工具改成按场号 + 次序轮转） |

### 1.2 Rust 侧带时间预算时的真实行为

读码（`sts2-search/src/coordinator.rs`，未改）加小样实测（第 5 节，负载平均 5–7）：

| 环节 | 守不守时 | 依据 |
|---|---|---|
| 主求解（单次束搜索 pass） | 守（软停）。`TimeWatchdog`（92–137 行）到 `soft_time_budget_ms` 置 `time_up`，波次内的工作线程检查；到时交回当时最好的结果 | 0.5 秒档所有 Rust 运行墙钟 500–504 ms |
| 自适应分级第 2、3 级 | 守。开始前查剩余时间（`has_time_for_3` 等），每级经 `run_adaptive_stage`（8676 行）按「从求解开始算的剩余时间」给本级软预算 | 同上（`Q001-Q04` 首领在 0.5 / 3 秒档跑到第 2、3 级） |
| 追加级（第 4 级起） | 守。每级开始前查 `has_time`（9563 行），级内同上 | 读码；小样里没触发到追加级 |
| 败局救援 | 守。进入前查剩余时间（10253 行），每一级经 `run_adaptive_stage` 用同一个起点算剩余时间 | 读码 + `q001-q01`（Rust 不限时全输的根）0.5 秒档墙钟 504 ms；救援是否实际触发没核对 |
| 取消标志 | 收到后交回手里最好的路线（`termination = "Cancelled"`，10519 行起仍返回 `Ok`） | 读码 |
| `sts2 solve --time-ms` + `--refine-turns N` | **不算在同一个预算里**：`refine.rs` 每次重解都用策略里同一个 `time_budget_ms`，最坏 (N+1) × T | 读码（改动前的 `refine::solve`） |
| `sts2 solve-host` | 不支持重解（只调 `solve_in_combat_host_v1_json`）。另有一处要注意：入口在求解结束后若墙钟 ≥ 请求的 `overallTimeoutMilliseconds`，**整条路线作废**、回失败响应（`sts2-ffi/src/host_wire.rs` 1747 行）；游戏内整体超时 = 预算 + 5 秒，平时碰不到 | 读码 |

结论：**没有发现搜索包不守时的地方**，软停的超出量在小样里 ≤ 4 ms。需要搜索包配合的问题见第 7 节（都是精度 / 口径层面的，不是不守时）。`stats.termination` 不能当「撞时限」的判据：自适应分级时它是被选中那一趟的终止原因，撞时限的那一趟没被选中时仍是 `None`（小样 `Q001-Q04` 0.5 秒档墙钟 501 ms、`termination` 为 `None`）；工具一律用墙钟 ≥ 0.95 × 预算判撞时限。

### 1.3 C# 侧

- 软预算：`HotSearchCoordinator.Solve` 取 `BudgetOverrideMilliseconds`（有就用它），否则自适应开启时取 `MaxCombatSolveSeconds`（夹在 1..600 秒）。两条路后面是同一个 `softBudgetMs`，分级的时间门控只看它；所以用 `BudgetOverrideMilliseconds = B` 就能做 0.5 秒档，行为与游戏内同一条路径（上游源码 `src/HotSearch/HotSearchCoordinator.cs` 285–289 行）。实测墙钟 ≤ B + 5 ms。
- 取消令牌：只在部分位置 `ThrowIfCancellationRequested`（398、1483、1534 行），别处收到取消会照常交回当时的结果。实测硬停与软预算同时到（余量 0）时 C# 正常返回、结果变差（见 5.2）。工具把「返回时令牌已取消且墙钟已过硬停时刻」记成 `hard_stop_returned`。
- 阶段性结果：要升到第 2 级之前通过 `onPreliminaryResult` 发出第 1 级的可用路线。硬停抛异常时工具用它（`hard_stop_preliminary`），没有就记无路线（`hard_stop_none`）。

## 2. 改了什么

### 2.1 Rust（`sts2-cli`）

- `refine.rs`：新增 `solve_budgeted` 与 `TimeBudget`。主求解与逐回合重解共用一个墙钟预算（从根导入完成后开始算）：
  - 主求解软预算 = 总预算 × `main_share`（不重解时拿满总预算）。
  - 重解第 t 次的软预算 = 剩余时间 ÷ 还剩的次数（前面没用完的顺延）；剩余不足 20 ms 不再开始新的一次（`stoppedBy = "deadline"`）。
  - 看门狗线程到「总预算 + 余量」时置取消标志硬停，搜索交回手里最好的路线；之后不再开始新的重解（`stoppedBy = "hardStop"`）。
  - 重解只在严格更好时采用，结果不会比主求解差。
  - 计时与求解器调用都可注入：单元测试用手动拨的钟，不睡眠（`time_budget_arithmetic`、`budgeted_refine_splits_remaining_time_and_stops_at_deadline`，另有极小真实预算的 `tiny_real_budget_returns_replayable_route`）。原 `refine::solve`（不带总预算）行为不变，原有测试照过。
- `sts2 solve`：
  - `--total-ms N [--main-share X] [--grace-ms N]`：走 `solve_budgeted`；给了它时 `--time-ms` 被忽略。余量默认 max(50 ms, N/10)。
  - 输入可以是宿主求解请求（顶层有 `liveState`，导入同 `solve-host` / `teacher-convert`），请求的 `isNonFinalAct3Boss` 为真时写进策略（同 `batch_bench.py prepare-host` 的旁置策略）。
  - `--boss-policy F`：首领房改用这份策略（同 `bench`）。
  - `--json` 输出另带 `timing`（主求解与各次重解的预算与墙钟、总墙钟、停止原因、是否硬停）、`rootKind`、`bossPolicy`、`isNonFinalAct3Boss`；标准错误打一行 `solve_wall_ms=… stopped_by=… hard_stopped=…`。
- `sts2 teacher-convert`（转换模式）：加 `--policy`，只影响终局 v2 的计价；根是宿主请求且 `isNonFinalAct3Boss` 为真时自动写进计价策略（与参照表 `csharp-teacher` 候选的打分方式一致）。

### 2.2 主求解比例（默认 0.5）

- 不限时的生产配置 + 重解 3 回合，在恢复语料 61 根上主求解约占全部展开节点的 41%（`docs/REFERENCE-V2-2026-11-30.md`：`prod-r0` 536 万 / `prod-r3` 1309 万），耗时约一半（144 / 287 秒）。
- 主求解的结果是重解的出发点和兜底；比例太小，0.5 秒档的主求解本身就会被截断（小样 `Q006-O023` 0.5 秒档：主求解自然要 327 ms，含重解那一行只给了 250 ms）。
- 主求解没用完的时间全部顺延给重解，所以比例只在主求解撞上限时起作用。
- 0.5 是最初拍的折中；第 11 节扫过之后默认改为 0.7。要扫就在正式测量时多加一个 `--main-share` 的配置（第 6 节）。

### 2.3 对拍器 / 脚本（`tools/lockstep-host/`）

- 新模式 `--timed-versus`（`TimedVersusRunner.cs`，`LockstepProgram.cs` 加入口；`VersusRunner.cs` 只把三个辅助方法改成 `internal`）：
  - 根：`--bundles DIR --only TAG,...`（恢复出的原局）或 `--gatekeeper 列表文件`（守门语料，按种子 / phase / 场次重新生成）。每场按当时的真游戏状态写一份宿主请求 `requests/<场>.json`，Rust 一律从它导入。核对过：小样 5 根重新生成的请求与入库的 `corpus/restored/host-requests/`、`corpus/gatekeeper/host-requests/` 除 `requestId` 外逐字相同。
  - 配置：`cs`；`rust-single` = `sts2 solve <请求> --policy prod.json --boss-policy prod-boss.json --dop 4 --total-ms B`；`rust-refine` = 同上加 `--refine-turns 3 --main-share 0.5`；可选 `rust-host` = 游戏内入口 `sts2 solve-host`（请求软预算改成 B、整体超时照游戏 B + 5 秒，只有单次、没有硬停），作对照。
  - 预算：`--budgets-ms 500,3000,30000`；C# 用 `BudgetOverrideMilliseconds = B`，硬停在 B + 余量（默认同 Rust：max(50, B/10)，`--grace-ms` 可改）。
  - 预热：开测前在第一场上跑 `--warmup`（默认 2）次 C#，每次 3 秒预算，不记录；Rust 也先跑一次（暖文件缓存）。
  - 重复：`--repeats 3`，配置顺序按（场号 + 次序）轮转；每次求解前 `GC.Collect`。
  - 裁判：C# 路线转成宿主轨迹（`VersusRunner.TracesFromPlan`），用 `sts2 teacher-convert <请求> <轨迹> --policy prod.json` 在 Rust 内核上回放、取 v2；Rust 路线直接用 `sts2 solve` 的 `finalOutcome`（同一个 `outcome::evaluate`，同一份计价策略）。C# 自己的裁判结局另记 `csJudge*`，作交叉核对（小样逐根一致）。
  - 计时：C# 是 `Solve` 调用前后的墙钟（不含抓根）；Rust 是进程内从根导入完成到交回结果的墙钟（`timing.wallMs`，不含进程启动、读请求与导入，约 20 ms，另记 `processWallMs`）；`rust-host` 是入口自己报的 `solve_wall_ms`（含请求解析与导入）。撞时限 = 墙钟 ≥ 0.95 × B；超出硬停 = 墙钟 > B + 余量。
  - 落盘与续跑：`results.jsonl` 逐条追加；重启时读已有行，（场，档，次，配置）齐了的跳过；整场失败也逐条记下，不重试。路线存 `routes/<配置>/<场>-b<B>-r<次>.json`（C# 另有 `.judge.json`）。
- `timed_versus.py`：
  - `restored-tags`：恢复语料正式测量的 61 根（`corpus/restored/reference.json` 的根）对应的对局包目录名，可按调试集 / 保留集、房间类型筛。
  - `gatekeeper-sample`：守门语料按房间类型分层、固定种子抽 N 场。已生成 `tools/lockstep-host/gatekeeper-sample-60.txt`（种子 20261201：普通 38、精英 12、首领 10）。
  - `report`：每根每档每个配置取中位（分数取 `median_low`，对应一次实际运行；耗时取中位），报各配置的胜场、v2 合计、耗时中位与 P95（按根的中位耗时算）、撞时限与超出硬停的运行比例、硬停 / 无路线 / 失败次数、重复间 v2 不一致的根数；Rust 各配置对 C# 的同场「Rust 好 / C# 好 / 相同」、合计差、胜场与胜负翻转；`--room` 可只看某类房间，`--json` 另存逐根明细。

## 3. 怎么跑

前提：`cargo build -p sts2-cli --release -j 4`（输出里有 `Finished`、没有 `error`），`dotnet build tools/lockstep-host/LockstepHost.csproj -c Release`；恢复用的对局包已解开在 `target/restore/bundles`（见 `tools/lockstep-host/README.md`「恢复社区对局包」）。每次运行前 `pgrep -x SlayTheSpire2`（不要 `-f`）确认没有游戏进程，宿主一律经 `run.sh`（前后比对存档目录、游戏 mods 目录、CombatSolver / Sentry 用户目录）。

```bash
TAGS=$(python3 -I tools/lockstep-host/timed_versus.py restored-tags)
pgrep -x SlayTheSpire2 || tools/lockstep-host/run.sh timed-restored-b500 --timed-versus \
  --sts2 $PWD/target/release/sts2 --bundles $PWD/target/restore/bundles --only $TAGS \
  --budgets-ms 500 --repeats 3 --dop 4 --configs cs,rust-single,rust-refine \
  --policy-dir $PWD/tools/policy-lab/policies --out $PWD/target/lockstep/timed-restored
python3 -I tools/lockstep-host/timed_versus.py report target/lockstep/timed-restored/results.jsonl --json target/lockstep/timed-restored/summary.json
```

中断后原命令重跑即可续上（同一个 `--out`）。不同档用不同的 `run.sh` 标签（`host.log` 在 `target/lockstep/<标签>/` 下，每次覆盖）、同一个 `--out`，报告会把各档放在一起。

## 4. 已知不公平之处与局限

1. **裁判是 Rust 内核**：两边路线都在 Rust 内核上回放打分。C# 路线在 Rust 上回放失败（内核差异）时没有 v2，记 `replay_failed`、不进同场比较；参照表的 61 条 C# 老师路线全部回放通过，但新求解出的路线不保证。反过来，Rust 路线如果利用了 Rust 内核与真游戏的差异，裁判看不出来（另有 `--replay-routes` 能在真游戏里核对）。C# 自己的裁判结局记在 `csJudge*`，可以对照。
2. **两边策略来源不同**：C# 用模组默认设置；Rust 用 `prod.json` / `prod-boss.json`（与上游生产映射逐字段对过，`solve-host` 与批跑节点数相同，见 `docs/REFERENCE-V2-2026-11-30.md` 2.1），不是逐请求的 `map_policy`。小样里 `rust-host`（游戏内入口、请求自带策略）与 `rust-single` 的结局逐根相同，节点数只差几个（并行度 4 的已知不可复现）。
3. **计时口径**：C# 在已热的进程内调用；Rust 每次一个新进程（不含启动，但页缓存、线程池是冷的；游戏内是常驻进程内的 C ABI）。Rust 计时不含请求解析与导入（约 20 ms），C# 不含抓根，两者大致对等，但不是严格同口径。
4. **硬停的余量**：两边的软预算都是 B，硬停在 B + max(50 ms, B/10)。余量为 0 时 C# 会在收尾阶段被取消、交回变差的结果（5.2），所以默认留了余量；这意味着「到时间硬停」实际是「软预算 B，硬上限 B + 10%」。报告里同时给撞时限与超出硬停的比例。
5. **重解的时间分配是拍的**（主求解 0.5、剩余均分、不足 20 ms 不开始），没扫过。
6. **并行度 4 不可复现**（`docs/REFERENCE-V2-2026-11-30.md` 第 1 节）且 C# 按时间截断本身也随负载变化，所以要 3 次取中位；中位只对付偶然噪声，机器负载高时整体偏向「谁更省时间」，必须在空闲时测。
7. **JIT 预热**：已在开测前预热 2 × 3 秒；长时间运行中 C# 的分层编译与 GC 状态仍可能漂移，配置顺序轮转只能部分抵消。
8. **只比开战第 1 回合的一次求解**：游戏内每回合会重新求解（并有路线缓存），整场打法可能不同。Rust 的「含重解」是离线近似（重解沿自己的路线走，不是游戏里的逐回合重算）。
9. **没做游戏内的 Rust 准入检查**（离线宿主里调它会段错误，同 `docs/VERSUS-2026-11-30.md`）。

## 5. 小样验证（只验证流程）

**以下数字只用来确认流程跑通、预算被遵守，不是结论。** 机器上同时有别的求解任务在跑（负载平均 5–7，12 核），每根每档只跑 1 次，样本 3 根。

### 5.1 三根三档

恢复语料调试集：`Q006-O024`（普通，储君 / INKLETS_NORMAL）、`Q006-O023`（精英，铁甲战士 / ENTOMANCER_ELITE）、`Q001-Q04`（首领，静默猎手 / LAGAVULIN_MATRIARCH_BOSS）。四个配置都跑（含 `rust-host`），预热 2 次。宿主运行 35 秒，三份清单（存档 4921 项、mods 503 项、CombatSolver / Sentry 74 项）前后无差异，运行前无游戏进程。

各配置的求解墙钟（含重解那一列另给「主求解墙钟 / 主求解预算」）：

| 根 | 预算 s | C# | Rust 单次 | Rust 含重解 | Rust 宿主入口 |
|---|---|---|---|---|---|
| Q006-O024 | 0.5 | 40 ms | 19 ms | 22 ms（主 19/250） | 20 ms |
| Q006-O024 | 3 | 32 ms | 21 ms | 24 ms（主 21/1500） | 24 ms |
| Q006-O024 | 30 | 30 ms | 19 ms | 24 ms（主 21/15000） | 22 ms |
| Q006-O023 | 0.5 | 427 ms | 327 ms | 455 ms（主 252/250） | 329 ms |
| Q006-O023 | 3 | 439 ms | 331 ms | 703 ms（主 322/1500） | 323 ms |
| Q006-O023 | 30 | 458 ms | 328 ms | 708 ms（主 325/15000） | 327 ms |
| Q001-Q04 | 0.5 | 502 ms | 501 ms | 501 ms（主 251/250） | 502 ms |
| Q001-Q04 | 3 | 3003 ms | 1739 ms | 1878 ms（主 1503/1500） | 1755 ms |
| Q001-Q04 | 30 | 3924 ms | 1737 ms | 2136 ms（主 1741/15000） | 1763 ms |

- 36 次运行全部有裁判结局；没有一次超出硬停（最大超出软预算 2.8 ms）；撞时限的 5 次都在预算上停住（`Q001-Q04` 的 0.5 秒档四个配置、3 秒档 C#）。
- 含重解的分配按设计工作：0.5 秒档主求解在 250 ms 处停，剩下的 250 ms 做完 3 次重解；3 秒档主求解撞 1500 ms、重解自然做完；30 秒档主求解自然搜完、重解也自然做完。
- 交叉核对：C# 路线在 Rust 裁判上的胜负、终局生命、用药数与 C# 自己的裁判结局 9 次全部相同；`rust-host` 与 `rust-single` 的 v2 9 组全部相同。
- `report` 能出表（三档各一张配置表与对比表）。续跑：同一命令重跑，读到 36 条、待跑 0 个，0.9 秒退出。

### 5.2 硬停路径

`Q001-Q04`、0.5 秒档、余量 0（硬停与软预算同时到），只为走一遍硬停分支：

- Rust 单次 / 含重解：501 ms 交回，`hardStopped` 为假（搜索先在软预算处自己停了）。
- C#：一次正常返回、一次返回时令牌已取消（记 `hard_stop_returned`，503 ms）。没有出现抛异常改用阶段性结果的情形，那条分支没有走到。

### 5.3 预热不足的影响（实测）

第一次跑硬停小样时预热只用了 0.5 秒预算的 1 次求解：C# 在 0.5 秒档只展开 5 386 个节点、输掉了这场；预热改成 3 秒 × 1 次后同一根同一档展开 44 293 / 46 174 个节点、打赢。冷 JIT 能差 8 倍，所以预热固定为每次 3 秒（与要测的档无关）。

### 5.4 守门语料路径

守门列表里抽 2 场（`s4026-high-risk-f011`、`s7001-sweep-f012`）、0.5 秒档跑一遍：重新生成的根与入库请求逐字相同，三个配置都有结局。

## 6. 正式测量的命令与耗时估计

### 6.1 命令

恢复语料 61 根（主），每档一次调用、同一个 `--out`（先跑 0.5 秒、3 秒，看情况再跑 30 秒）：

```bash
TAGS=$(python3 -I tools/lockstep-host/timed_versus.py restored-tags)
COMMON="--timed-versus --sts2 $PWD/target/release/sts2 --bundles $PWD/target/restore/bundles --only $TAGS --repeats 3 --dop 4 --configs cs,rust-single,rust-refine --policy-dir $PWD/tools/policy-lab/policies --out $PWD/target/lockstep/timed-restored"
pgrep -x SlayTheSpire2 || tools/lockstep-host/run.sh timed-restored-b500   ${=COMMON} --budgets-ms 500
pgrep -x SlayTheSpire2 || tools/lockstep-host/run.sh timed-restored-b3000  ${=COMMON} --budgets-ms 3000
pgrep -x SlayTheSpire2 || tools/lockstep-host/run.sh timed-restored-b30000 ${=COMMON} --budgets-ms 30000
python3 -I tools/lockstep-host/timed_versus.py report target/lockstep/timed-restored/results.jsonl --json target/lockstep/timed-restored/summary.json
python3 -I tools/lockstep-host/timed_versus.py report target/lockstep/timed-restored/results.jsonl --room Elite,Boss
```

守门语料 60 场（常规局面对照），同样三档：

```bash
GK="--timed-versus --sts2 $PWD/target/release/sts2 --gatekeeper $PWD/tools/lockstep-host/gatekeeper-sample-60.txt --repeats 3 --dop 4 --configs cs,rust-single,rust-refine --policy-dir $PWD/tools/policy-lab/policies --out $PWD/target/lockstep/timed-gatekeeper"
pgrep -x SlayTheSpire2 || tools/lockstep-host/run.sh timed-gk-b500   ${=GK} --budgets-ms 500
pgrep -x SlayTheSpire2 || tools/lockstep-host/run.sh timed-gk-b3000  ${=GK} --budgets-ms 3000
pgrep -x SlayTheSpire2 || tools/lockstep-host/run.sh timed-gk-b30000 ${=GK} --budgets-ms 30000
python3 -I tools/lockstep-host/timed_versus.py report target/lockstep/timed-gatekeeper/results.jsonl --json target/lockstep/timed-gatekeeper/summary.json
```

（`${=VAR}` 是 zsh 的分词写法；bash 下去掉 `=`。）要扫主求解比例，就另开一个 `--out`、`--configs rust-refine --main-share 0.7`，与上面的 C# 结果合并报告（`report` 接受多个文件）。跑之前确认空闲内存不低于 3 GB；同时只跑这一个重型进程。

### 6.2 耗时估计（恢复语料 61 根 × 3 次 × 三方）

每次运行的耗时 ≈ min(自然搜完的耗时, B + 余量)，外加每次约 0.1–0.2 秒的开销（Rust 子进程约 20 ms、C# 路线的裁判一次 `teacher-convert`、三次 `GC.Collect`），每场恢复一次（小样不到 1 秒），预热约 7 秒。自然耗时用上一轮恢复语料 30 秒档对比（`target/lockstep/teacher-t30/results.jsonl`，C# 与 Rust 生产配置，并行度 4，当时机器有负载，只作量级参考）：C# 中位 0.59 秒、64 根合计 152 秒，30 秒档撞上限 1 根；Rust 单次中位 0.29 秒、合计 102 秒；含重解按不限时 `prod-r3` / `prod-r0` 的耗时比约 2 倍估。

| 档 | 一遍（61 根 × 三方）搜索耗时估计 | × 3 次 + 开销 | 上限（每次都跑满 B + 余量） |
|---|---|---|---|
| 0.5 秒 | 约 70 秒 | **约 5 分钟** | 约 6.5 分钟 |
| 3 秒 | 约 180 秒 | **约 10 分钟** | 约 32 分钟 |
| 30 秒 | 约 380 秒 | **约 20 分钟** | 约 5 小时 |

三档合计估计约 35 分钟（留余量按 1 小时安排）。上限只在几乎每根都撞 30 秒时才会出现；上一轮 30 秒档两边各只有 1 根撞上限，所以 30 秒档多半远低于上限。守门语料局面更简单（上一轮随机阵容 C# 中位 0.2 秒），估计不到恢复语料的一半。

**30 秒档的缩减方案**（真要缩时按顺序选）：

1. 30 秒档只跑 1 次（`--repeats 1`）：估计约 7 分钟，上限约 1.7 小时。理由：30 秒档两边大多自然搜完，重复之间只剩并行度 4 的小幅不可复现。
2. 30 秒档只跑精英与首领：`--only $(python3 -I tools/lockstep-host/timed_versus.py restored-tags --room Elite,Boss)`（41 根），普通战在 3 秒档已基本自然搜完（推断，待 3 秒档的撞时限比例确认）。
3. 先跑 0.5 / 3 秒档，用报告里各配置「撞时限」的比例判断：3 秒档撞时限的根很少时，30 秒档只跑这些根（`--only` 列出）。

## 7. 需要搜索包配合的问题

都不是「不守时」，是精度与口径：

1. `stats.termination` 不反映「撞过时限」（自适应分级时是被选中那一趟的终止原因）。建议搜索包另报「是否有任何一趟因时间停下」。工具现在只能按墙钟判。
2. 软停的粒度是一个波次：小样里超出 ≤ 4 ms，但宽束、长连锁的根理论上可以更大（`TimeWatchdog` 只在波次内的检查点生效）。如果正式测量里「超出硬停」的比例不为 0，要看是哪一段没检查时间。
3. `solve_in_combat_host_v1_json` 在墙钟 ≥ 整体超时时丢弃已经找到的路线（`sts2-ffi`，不是搜索包；记在这里供改那边的人参考）。

## 8. 复现

```bash
cargo test --workspace --release -j 4
TAGS=Q006-O024,Q006-O023,Q001-Q04
pgrep -x SlayTheSpire2 || tools/lockstep-host/run.sh timed-smoke --timed-versus --sts2 $PWD/target/release/sts2 \
  --bundles $PWD/target/restore/bundles --only $TAGS --budgets-ms 500,3000,30000 --repeats 1 \
  --configs cs,rust-single,rust-refine,rust-host --policy-dir $PWD/tools/policy-lab/policies --out $PWD/target/lockstep/timed-smoke
python3 -I tools/lockstep-host/timed_versus.py report target/lockstep/timed-smoke/results.jsonl
```

## 9. 正式测量结果（2026-12-01 03:30–04:07）

条件：主线 `ee86906` 的二进制；Apple M6、接电源、低电量模式关、机器上没有别的求解或构建任务（平均负载 3~6，来自测量本身）；双方 4 线程；C# 预热 2×3 秒；每根每档每个配置 3 次取中位数；裁判为 Rust 内核回放 + v2 默认口径。Rust 含重解 = 主求解与逐回合重解 3 回合共用同一个墙钟预算，主求解最多占一半（`--main-share` 默认 0.5，没有扫过）。六个批次全部正常结束，存档目录前后无差异，没有一次求解超出硬停。

### 9.1 恢复语料 61 根（真实原局，偏难：首领 / 精英 41 根，普通 20 根）

| 预算 | 配置 | 胜 | v2 合计 | 耗时中位 ms | 耗时 P95 ms | 撞时限 | 同场对 C#：Rust 好 / C# 好 / 相同 | 合计差 |
|---|---|---|---|---|---|---|---|---|
| 0.5 秒 | C# | 56 | 1698.60 | 445 | 509 | 45% | — | — |
| 0.5 秒 | Rust 单次 | 58 | 1651.50 | 284 | 503 | 34% | 17 / 25 / 19 | −47.10 |
| 0.5 秒 | Rust 含重解 | 56 | 1747.75 | 421 | 501 | 44% | 20 / 20 / 21 | +49.15 |
| 3 秒 | C# | 59 | 1785.40 | 499 | 3010 | 8% | — | — |
| 3 秒 | Rust 单次 | 61 | 1784.25 | 279 | 2384 | 5% | 17 / 26 / 18 | −1.15 |
| 3 秒 | Rust 含重解 | 61 | 1960.20 | 620 | 2947 | 7% | 26 / 14 / 21 | +174.80 |
| 30 秒 | C# | 60 | 1822.80 | 487 | 6260 | 2% | — | — |
| 30 秒 | Rust 单次 | 61 | 1787.45 | 277 | 2347 | 0% | 16 / 27 / 18 | −35.35 |
| 30 秒 | Rust 含重解 | 61 | 1975.20 | 607 | 4316 | 0% | 25 / 14 / 22 | +152.40 |

只看首领与精英（41 根），30 秒档：C# 863.80、Rust 单次 864.45、Rust 含重解 1026.20。由此推出普通战 20 根：C# 959.00、Rust 单次 923.00、Rust 含重解 949.00——**普通战上 Rust 落后**。

### 9.2 守门语料抽样 60 场（随机阵容，常规局面：普通 38、精英 12、首领 10）

| 预算 | 配置 | 胜 | v2 合计 | 耗时中位 ms | 耗时 P95 ms | 同场对 C#：Rust 好 / C# 好 / 相同 | 合计差 |
|---|---|---|---|---|---|---|---|
| 0.5 秒 | C# | 54 | 3796.80 | 314 | 504 | — | — |
| 0.5 秒 | Rust 单次 | 53 | 3721.95 | 143 | 502 | 4 / 13 / 43 | −74.85 |
| 0.5 秒 | Rust 含重解 | 53 | 3746.95 | 206 | 501 | 5 / 9 / 46 | −49.85 |
| 3 秒 | C# | 55 | 3866.15 | 326 | 1808 | — | — |
| 3 秒 | Rust 单次 | 54 | 3748.30 | 144 | 1269 | 5 / 14 / 41 | −117.85 |
| 3 秒 | Rust 含重解 | 54 | 3798.30 | 210 | 2825 | 8 / 8 / 44 | −67.85 |
| 30 秒 | C# | 55 | 3866.15 | 318 | 1783 | — | — |
| 30 秒 | Rust 单次 | 54 | 3748.30 | 144 | 1238 | 5 / 14 / 41 | −117.85 |
| 30 秒 | Rust 含重解 | 55 | 3818.30 | 207 | 3680 | 8 / 8 / 44 | −47.85 |

30 秒档 C# 更好的根几乎全是普通战，三根占了差距的大头（−26、−19、−18）。

### 9.3 读法

- **偏难的真实原局**：给够 3 秒，Rust 含重解领先 C# 约 150~175 分并多赢 1~2 根；Rust 单次搜索与 C# 持平或略低。0.5 秒时含重解仍高 49 分，但胜场比单次搜索少 2 根——时间太紧时把一半预算留给重解，主求解来不及找到胜路；主求解占比应当随预算调整，待扫。
- **常规的随机阵容**：C# 领先。Rust 单次搜索低约 75~118 分，含重解低约 48~68 分。差距集中在普通战。这与恢复语料里普通战那 20 根的方向一致。
- **速度**：能自然搜完时 Rust 单次搜索的耗时中位数约是 C# 的 45%~57%（277 对 487 毫秒；144 对 318 毫秒）；含重解后与 C# 相当或略慢。3 秒预算下三方撞时限的比例都在 10% 以内。
- 3 秒与 30 秒的结果几乎相同：绝大多数根在 3 秒内自然搜完，再给时间没有用——与「加预算边际收益很低」的结论一致。

### 9.4 局限

- 抽样的 60 场守门语料是在划分之前按房间类型分层抽的，调试集 25、保留集 29、守门集 6 混在一起；协调者看过这 60 场的逐根分差（只到分数，没有追踪）。之后针对「普通战落后」的排查只用调试集的根。
- 每根 3 次的中位数；重复之间 v2 有差异的根：C# 有 1 根，Rust 为 0。
- C# 按模组默认策略映射，Rust 用 `prod.json` / `prod-boss.json`；两边策略来源不同。
- 没有测「游戏内每回合重新求解」的实际打法，只比了开战时一次求解给出的整条路线。

## 10. 第二次正式测量：回合内去重之后（2026-12-01 08:27–09:02）

条件同第 9 节（Apple M6、接电源、低电量模式关、机器上没有别的求解或构建任务、双方 4 线程、C# 预热、每根 3 次取中位数）。Rust 二进制换成主线 `fd9d607` 之后合入了回合内 / 回合边界排列克隆上限的版本（`docs/INTURN-EXPERIMENTS-2026-12-01.md`；打分没有变）。C# 是同一个程序，数字与第 9 节几乎逐项相同，可以当作两次测量之间的对照。

### 10.1 恢复语料 61 根

| 预算 | 配置 | 胜 | v2 合计 | 对 C# 的合计差（第 9 节的值） | 同场 Rust 好 / C# 好 / 相同 | 耗时中位 ms | 撞时限 |
|---|---|---|---|---|---|---|---|
| 0.5 秒 | C# | 56 | 1698.60 | — | — | 459 | 48% |
| 0.5 秒 | Rust 单次 | 60 | 1824.65 | **+126.05**（−47.10） | 19 / 17 / 25 | 279 | 36% |
| 0.5 秒 | Rust 含重解 | 59 | 1901.20 | **+202.60**（+49.15） | 26 / 8 / 27 | 446 | 43% |
| 3 秒 | C# | 59 | 1785.40 | — | — | 501 | 8% |
| 3 秒 | Rust 单次 | 61 | 1916.55 | **+131.15**（−1.15） | 16 / 17 / 28 | 274 | 5% |
| 3 秒 | Rust 含重解 | 61 | 2017.10 | **+231.70**（+174.80） | 25 / 7 / 29 | 881 | 8% |
| 30 秒 | C# | 60 | 1822.80 | — | — | 488 | 2% |
| 30 秒 | Rust 单次 | 61 | 1920.55 | **+97.75**（−35.35） | 15 / 17 / 29 | 271 | 0% |
| 30 秒 | Rust 含重解 | 61 | 2021.10 | **+198.30**（+152.40） | 25 / 6 / 30 | 863 | 0% |

### 10.2 守门语料抽样 60 场

| 预算 | 配置 | 胜 | v2 合计 | 对 C# 的合计差（第 9 节的值） | 同场 Rust 好 / C# 好 / 相同 | 耗时中位 ms | 撞时限 |
|---|---|---|---|---|---|---|---|
| 0.5 秒 | C# | 54 | 3796.80 | — | — | 315 | 30% |
| 0.5 秒 | Rust 单次 | 53 | 3772.95 | −23.85（−74.85） | 5 / 6 / 49 | 170 | 18% |
| 0.5 秒 | Rust 含重解 | 53 | 3767.95 | −28.85（−49.85） | 4 / 6 / 50 | 252 | 13% |
| 3 秒 | C# | 55 | 3866.15 | — | — | 326 | 4% |
| 3 秒 | Rust 单次 | 54 | 3793.00 | −73.15（−117.85） | 4 / 8 / 48 | 174 | 3% |
| 3 秒 | Rust 含重解 | 53 | 3778.95 | **−87.20（−67.85，变差）** | 5 / 8 / 47 | 262 | 9% |
| 30 秒 | C# | 55 | 3866.15 | — | — | 322 | 0% |
| 30 秒 | Rust 单次 | 55 | 3797.00 | −69.15（−117.85） | 4 / 8 / 48 | 172 | 0% |
| 30 秒 | Rust 含重解 | 55 | 3842.30 | −23.85（−47.85） | 6 / 7 / 47 | 260 | 0% |

### 10.3 读法

- **去重的收益在同样时间下站得住**。它让每秒处理的节点少了约两成，但恢复语料上单次搜索在三档预算下都从「落后或持平」变成领先 C# 约 100~130 分，0.5 秒档多赢 2 根（58 → 60）；守门抽样上单次搜索对 C# 的落后缩小了约四成。耗时中位数基本没变（恢复 277 → 271 毫秒，守门 144 → 172 毫秒）。
- **偏难的真实原局**：Rust 现在不靠重解也领先 C#；含重解领先约 200~230 分。
- **常规的随机阵容**：仍然落后 C#，单次搜索约 −24 到 −73，含重解 30 秒档 −24。没有一档反超。
- **3 秒档的含重解在守门抽样上反而变差了**（−67.85 → −87.20，胜场 54 → 53，比同档的单次搜索还少赢 1 根）。原因在预算分配：主求解最多只占一半预算（1.5 秒），去重后吞吐下降，更多的根在 1.5 秒内搜不完，被截断的主求解加上重解不如把 3 秒都给主求解。0.5 秒档也有同样的迹象（含重解 53 胜，不比单次多）。主求解占比需要调高或改成「主求解自然搜完才开始重解」——见第 11 节的扫描。
- 3 秒与 30 秒的差别仍然很小；守门抽样上 30 秒比 3 秒只在含重解那一行多出约 63 分（3 秒时含重解被预算分配拖累）。

## 11. 主求解占预算的比例：0.5 → 0.7（2026-12-01 09:02–09:19）

第 10 节发现 3 秒档的含重解在守门抽样上被预算分配拖累。同样的条件下只跑 Rust 含重解，扫了两个比例（0.5 的数取自第 10 节）：

| 语料 | 预算 | 占比 0.5 | 占比 0.7 | 占比 0.85 |
|---|---|---|---|---|
| 恢复 61 根 | 0.5 秒 | 1901.20（59 胜） | 1909.50（59 胜） | 1913.20（60 胜） |
| 恢复 61 根 | 3 秒 | 2017.10（61 胜） | 2011.10（61 胜） | 2006.10（61 胜） |
| 守门抽样 60 场 | 0.5 秒 | 3767.95（53 胜） | 3772.95（53 胜） | 3772.95（53 胜） |
| 守门抽样 60 场 | 3 秒 | 3778.95（53 胜） | 3799.00（54 胜） | 3799.00（54 胜） |
| 四格合计 | | 11465.20（226 胜） | 11492.55（227 胜） | 11491.25（228 胜） |

- 0.7 与 0.85 的合计几乎相同，都比 0.5 高约 27 分并多赢 1~2 根；恢复语料 3 秒档随占比升高略降（重解的时间变少），守门抽样 3 秒档在 0.7 就恢复到不低于单次搜索（3799 对 3793）。
- **决定：默认改为 0.7**（`sts2-cli` 的 `DEFAULT_MAIN_SHARE` 与对拍器 `--main-share` 的默认值）。0.85 多赢的那 1 根在 0.5 秒档，差别在一根的量级，不足以再往上调。
- 守门抽样上含重解相对单次搜索的收益在 3 秒档只有约 6 分，30 秒档约 45 分；按节点截断、不限时的批跑里同一批根的收益要大得多。也就是说常规局面上重解的收益有一部分要靠更长的时间才能拿到——之后做多候选并行重解时，这里是该并行化的地方。
