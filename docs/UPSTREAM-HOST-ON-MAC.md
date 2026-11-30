# 上游离线宿主在本机（Apple Silicon macOS）上的构建与运行

对象：`upstream/CombatSolver`（提交 b3398d8e，1.0.6）的 `tools/search/OfflineSearchHarness`。
实测日期 2026-11-30；游戏 v0.114.0，dotnet SDK 9.0.109（Homebrew）。

结论：模组与宿主都能编过（0 警告 0 错误），宿主无界面启动，`--fuzz-combat` 让真游戏 `sts2.dll` 的战斗逻辑和 C# `HotKernel` 逐步对拍：5 场与 20 场都是 0 差异、0 崩溃。上游被跟踪的文件一处没改。

## 1. 本机路径（`local.props`）

上游 csproj 只给了 Windows 和 Linux 的默认路径。本机在 `upstream/CombatSolver/local.props` 放了下面这份文件，两个 csproj 都会导入。上游 `.gitignore` 第 8 行已经忽略了它（`git check-ignore -v local.props` 实测命中）。

```xml
<Project>
  <PropertyGroup>
    <SteamRoot>$(HOME)/Library/Application Support/Steam</SteamRoot>
    <Sts2Dir>$(SteamRoot)/steamapps/common/Slay the Spire 2</Sts2Dir>
    <Sts2DataDir>$(Sts2Dir)/SlayTheSpire2.app/Contents/Resources/data_sts2_macos_arm64</Sts2DataDir>
    <RitsuWorkshopRoot>$(SteamRoot)/steamapps/workshop/content/2868840/3747602295</RitsuWorkshopRoot>
    <RitsuLibDir>$(RitsuWorkshopRoot)/compat/0.114.0</RitsuLibDir>
    <RitsuLibReferenceTarget>0.114.0</RitsuLibReferenceTarget>
    <CopyModOnBuild>false</CopyModOnBuild>
    <StageRustCombatKernelEnabled>false</StageRustCombatKernelEnabled>
    <BuildRustCombatKernelOnBuild>false</BuildRustCombatKernelOnBuild>
  </PropertyGroup>
</Project>
```

后三项是安全开关，命令行里也重复写一遍：

- `CopyModOnBuild=false`：关掉 `CombatSolver.csproj` 里的 `CopyMod` target（它会往 `<游戏>/mods/CombatSolver` 拷 DLL）。`tools/build/RustCombatKernel.targets` 里的 `CopyModRustCombatKernel` 也受这个属性控制，同样关掉。
- `StageRustCombatKernelEnabled=false`、`BuildRustCombatKernelOnBuild=false`：不调用 cargo，也不按 `.so` 文件名搬运 Rust 产物。
- 不要建 `.local/presence.props`。没有它，`PresenceEndpoint` 就不会写进程序集元数据（在线统计用的就是这个）。

## 2. 构建

```bash
cd /Users/iniad/Projects/sts2-combat-kernel/upstream/CombatSolver
```

```bash
dotnet build CombatSolver.csproj -c Release -p:CopyModOnBuild=false -p:StageRustCombatKernelEnabled=false -p:BuildRustCombatKernelOnBuild=false
```

实测 11.2 s，0 警告 0 错误。产物在 `.godot/mono/temp/bin/Release/CombatSolver.dll`（Godot.NET.Sdk 4.5.1 的输出位置，被 .gitignore 忽略）。

```bash
dotnet build tools/search/OfflineSearchHarness/OfflineSearchHarness.csproj -c Release
```

实测 6.9 s，0 警告 0 错误。产物在 `.local/tool-build/OfflineSearchHarness/bin/Release/net9.0/`。`tools/Directory.Build.props` 定了这个位置，也被忽略。各个路径都写死在同目录的 `OfflineSearchHarness.runtimeconfig.json` 里（`Sts2DataDir`、`CombatSolverDll` 等）；也可以用环境变量 `OFFLINE_HARNESS_STS2_DATA_DIR` / `OFFLINE_HARNESS_COMBATSOLVER_DLL` 覆盖。

## 3. 运行方式

Mac 上没有 `.exe`。推荐用 `dotnet` 加 DLL 的方式运行：

```bash
dotnet /Users/iniad/Projects/sts2-combat-kernel/upstream/CombatSolver/.local/tool-build/OfflineSearchHarness/bin/Release/net9.0/OfflineSearchHarness.dll --help
```

同目录还有原生 apphost `OfflineSearchHarness`（Mach-O arm64）。直接运行会报 `You must install .NET`，原因是 Homebrew 的 dotnet 不在默认位置。补上 `DOTNET_ROOT` 就能跑（实测）：

```bash
DOTNET_ROOT=/opt/homebrew/opt/dotnet/libexec /Users/iniad/Projects/sts2-combat-kernel/upstream/CombatSolver/.local/tool-build/OfflineSearchHarness/bin/Release/net9.0/OfflineSearchHarness --check-hot-layout
```

本机检查用的包装脚本是 `target/host-check/run.sh <标签> <参数...>`。它在 `target/host-check` 下运行宿主，前后各快照一次（`snap.sh`），然后对比快照。

## 4. 实测结果（工作目录 `target/host-check`）

| 命令 | 退出码 | 耗时 | 关键输出 |
|---|---|---|---|
| `--help` | 0 | 0.07 s | 打印用法 |
| `--check-hot-layout` | 0 | 0.11 s | `ALL --check-hot-layout CHECKS PASSED in 48 ms` |
| `--audit-hot-coverage` | 0 | 1.41 s | `ALL --audit-hot-coverage CHECKS PASSED (0 gaps, 185/185 reflection checks) in 1347 ms` |
| `--verify-hot-parity --gate A` | 0 | 5.11 s | `Gate A Summary: 19/19 PASS, 0 FAIL` |
| `--verify-hot-parity --gate B` | 0 | 10.45 s | `Gate B1 Summary: 246 steps across 6 characters, 0 failure(s)`；`Gate B2 Summary: 0 failure(s)` |
| `--fuzz-combat --fights 5 --seed 4026 --max-turns 30 --dump-dir target/host-check/fuzz` | 0 | 3.64 s | `fights_run=5 pass_fights=5 total_steps=122`；`diff_buckets=0 crash_buckets=0` |
| `--fuzz-combat --fights 20 --seed 4026 --max-turns 30 --dump-dir target/host-check/fuzz20` | 0 | 6.96 s | `fights_run=20 pass_fights=20 total_steps=480`；`Cards=283 (played=193) ... Monsters=24`；`diff_buckets=0 crash_buckets=0` |

Gate C 是微基准，没跑。完整输出在 `target/host-check/out-*.log`。所有带游戏初始化的命令都会打一行 `SentryGodotInitializer: Sentry GDExtension not loaded in this process; skipping.`，说明 Sentry 没有初始化。

`--fuzz-combat` 判定「通过」的依据是：每一步之后，`HotContinuationStamp.CaptureFromHot` 和 `ContinuationStamp.CaptureLive` 两个文本戳逐字相同，并且胜负结局一致。它不是全字段对比。

## 5. 存档与设置安全

读源码得出的结论：

- 存档层：`GameBootstrap.InitializeStaticState`（`GameBootstrap.cs:343-361`）用纯内存实现的 `MemorySaveStore`，替代真实的 `SaveManager`（`MockInstanceForTesting`）。宿主不调用 `InitProfileId`，`_currentProfileId` 直接设为 1。迁移表不注册。`ProgressSaveManager.SaveProgress` 和 `RunManager.WriteReplay` 都被打补丁跳过（`GameBootstrap.cs:300-309`）。
- Godot 文件接口：`FileAccess.Open`、`DirAccess.Open` 返回 null，`ProjectSettings.GlobalizePath` 原样返回传入的串，`OS.GetUserDataDir` 所在的类整个跳过了静态构造。
- 模组设置：宿主走的是 `SolverSettings.ApplyForTesting`，只改内存（`src/Runtime/SolverSettings.cs:516`）。会写 `user://combat_solver_settings.json` 的 `Load`/`SaveLocked` 宿主不调用。即便被调到，路径也只是相对路径 `user:/...`，指不到真实目录（推断）。模组日志写到 `<输出目录>/logs`，`--fuzz-combat` 不初始化模组日志。
- 遥测：`RunStatistics.Start` 和 `OnlinePresence.Start` 都需要一个 `NGame` 宿主节点，而离线宿主不构造 `NGame`。本地构建没有 `PresenceEndpoint`。Sentry 的初始化器自己打印了「not loaded … skipping」。

实测对比的是以下目录的文件清单、大小和 mtime（`stat -f '%m %z %N'`）：

- `~/Library/Application Support/SlayTheSpire2/`（4920 个文件）
- 游戏的三个 `mods/` 目录
- `~/Library/Application Support/CombatSolver/`
- `~/Library/Application Support/Sentry/`

每次运行前后各记一次，7 次运行全部没有差异；构建前后也没有差异。存档目录与 mods 目录从最初基线到最后一次运行后都没有差异（Sentry 目录是从第一次运行宿主前开始纳入记录的）。快照文件是 `target/host-check/snap-*.txt`。

## 6. 踩到的坑

1. 默认的 `Sts2DataDir` 指向 `data_sts2_linuxbsd_x86_64`，Mac 上要用 `SlayTheSpire2.app/Contents/Resources/data_sts2_macos_arm64`。用上面的 `local.props` 解决。
2. 原生 apphost 找不到 Homebrew 的 dotnet。用 `dotnet xxx.dll` 运行，或者设 `DOTNET_ROOT=/opt/homebrew/opt/dotnet/libexec`。
3. 宿主启动时 Harmony 会给 `Godot.OS.GetName` 打补丁，让它返回 `"Windows"`（`GameBootstrap.cs:218`）。目前对战斗逻辑没有影响，对拍时要记住这一点。
4. `--fuzz-combat` 在 `--fights 5` 时打了 4 行 `[WARN] Asset not cached: res://images/...`，这是无害的资源告警。

## 7. 对拍接入方案（侦察结论，未实现）

### a. 真游戏一步怎么走

- 建局：`RealCombatDriver.StartCombat`（`RealCombatDriver.cs:139`）→ `EnterCombatAsync`（:333，`RunState.CreateForNewRun` + `SetUpNewSingleplayer(shouldSave:false)` + 注入牌组、遗物、药水），然后推进到玩家第 1 回合。场景规格来自 `FuzzScenarioGenerator.Generate(fights, seed, phase, maxTurns)`（`CombatDiffFuzzer.cs:362`）。
- 一步：`RealCombatDriver.RunRealCombatAction`（:198）
  - 出牌：`card.TryManualPlay(target)`（:224）
  - 用药：`potion.EnqueueManualUse(target)`（:238）
  - 结束回合：`CombatManager.OnEndedTurnLocally()` 加 `ActionQueueSynchronizer.RequestEnqueue(new EndPlayerTurnAction(...))`（:243-245）
- 选牌回填：在 `RunManager.Instance.CardSelectorStack.PushSelector(player, new LockstepCardSelector(...))` 的作用域里执行这一步（`CombatDiffFuzzer.cs:647-652`）。选牌器的定义在 `CombatDiffFuzzer.cs:25-163`，按 HotKernel 选出的 `RecordedFuzzChoice` 去匹配真实的 `CardModel`。
- 动作绑定：`BindToLiveAction`（`CombatDiffFuzzer.cs:1174`）把手牌下标和敌人 `CombatId` 映射成真实对象，同时核对牌名。
- 一步的边界（:255-325）满足以下全部条件才算走完：
  - `ActionExecutor.FinishedExecutingActions()` 已完成，且 `!IsRunning`，即动作队列已排空
  - 当前是玩家方回合，处于 `PlayerTurnPhase.Play`
  - `!PlayerActionsDisabled`，且玩家没有处于准备结束回合的状态
  - 如果这一步是结束回合，还要求回合号已经增加
  - 战斗结束时以 `!IsInProgress && !IsEnding` 为准
  
  宿主用 `MainLoopContext.DrainPending/PumpOnce` 代替 Godot 帧；`TestMode.IsOn=true` 让 `ActionExecutor` 走同步分支。
- 主导方：现在的 fuzz 由 HotKernel 主导。HotKernel 先枚举合法动作、选动作和选项（:595-623），真游戏再照着执行。

### b. DTO 与 Rust 两种输入格式的关系

- host v1 的 `HostSolveRequest.live_state` 类型就是 `sts2_kernel::snapshot::LiveStateJson`（`sts2-ffi/src/host_wire.rs:157`，`snapshot.rs:335`）。C# 端用 camelCase 序列化的 `RustKernelLiveStateDto` 和它是同一个结构。因此 host_wire 不做格式转换，只把请求顶层的元数据抄进 `live_state`（`host_wire.rs:1580-1599`，函数 `solve_in_combat_host_v1_json`，:1480）：
  - 抄进去的字段：`characterId`、`ascension`、`gameMode`、`dominionId`、`runModelIds`（:1584-1595，过滤掉 `MULTIPLAYER_SCALING_MODEL`）、`encounterIsWeak`、`initialEncounterMonsterCount`、`totalFloor`、`hasMurderousModifier`
  - 抄完后调用 `import_live_state`（:1602）
  - 最后把 `act_index/map_col/map_row` 写进 `static_ctx`（:1624-1628）
- `sts2 step` 用的是 `OracleStepRequest { state: LiveStateJson, actions }`（`sts2-ffi/src/lib.rs:66`，`step_oracle_json` 在 :119，C ABI `sts2_rs_step_oracle` 在 :292）。
- 能直接喂给 `sts2 step`，不必走求解入口，前提是在 C# 侧自己补两件事（推断，未实测）：
  1. 把 `CaptureHostMetadata` 的上述字段并进 state 的 JSON，并照 :1584-1595 过滤 run model。不补的话，`LiveStateJson` 里这些字段是 `#[serde(default)]`，会静默变成 None/0/空。
  2. 接受一个限制：`act_index/map_col/map_row` 在 step 入口无法传入，导入时固定为 0（`snapshot.rs:1344-1346`）。依赖它们的效果在 step 下不可比；如果要精确，就需要给 Rust 侧加一个新入口，那就不属于上游五个包了。
- 动作格式：`OracleActionJson`（`lib.rs:36`）的 `cardHandle`、`targetHandle` 是这一份 state 里的柄，`choices` 是 `ChoiceRequest.candidates` 的下标。

### c. 抓取器能否在离线宿主里调用

- `InCombatLiveStateCapturer.Capture(state, battleDamage)`（`InCombatLiveStateCapturer.cs:77`）和 `CaptureHostMetadata`（:36）只读 `CombatState`、`RunState` 和 `CombatManager.Instance.History`。不碰 `NGame`、节点单例或主线程断言（grep 结果）。宿主里这些对象都在，`NGame._mainThreadId` 也已被设为当前线程。所以静态上看可以在任意一步边界调用（推断，未实测）。
- 柄是每次抓取时重新编号的（:103-128，按牌组再按各牌堆的顺序从 1 编起）。两次抓取之间柄号不稳定，所以比较时必须把柄换成「牌堆名 + 位置 + 牌 ID + 升级」这样的规范键，不能直接逐字段 diff。
- 准入检查 `InCombatRustKernelEligibility.AssessHostEligibility`（:70-218）不是抓取的前置条件，`SolverController.cs:3956-4025` 是先判准入再抓取的。对拍可以不调用它。如果调用，有两处在离线环境下可能出问题（推断）：
  - `RitsuLibFramework.GetMaxHandSize`（:181）：离线没有初始化 RitsuLib
  - `ReleaseInfoManager.Instance`（`InCombatRustKernelBridge.cs:232`）：取不到时返回 null，按「版本未知」放行
  
  宿主建局用的是 `UnlockState.all`，能过 `partial_unlocks` 检查。抓取本身遇到不支持的东西会抛 `InCombatLiveCaptureUnsupportedException`，对拍应该把这类场次记为「跳过」。

### d. 最小实现方案（推断）

- 放置位置：在本仓库新建 `tools/lockstep-host/`，里面放一个新 csproj，不改上游文件。
  - csproj 用 `<Compile Include="../../upstream/CombatSolver/tools/search/OfflineSearchHarness/*.cs" Exclude="...Program.cs" />` 链接上游宿主源码，再加一个自己的 `Program.cs` 和 `RustLockstepFuzzer.cs`。
  - 引用路径照抄 `OfflineSearchHarness.csproj`，包括 Publicizer 和 `RuntimeHostConfigurationOption`。
  - 上游模组只对名叫 `OfflineSearchHarness` 的程序集开放内部成员（`CombatSolver.csproj` 的 `InternalsVisibleTo`），所以新程序集的 `AssemblyName` 也必须叫 `OfflineSearchHarness`，或者用 Publicizer 公开 `CombatSolver`。
  - 引用的 `CombatSolverDll` 是上游的构建产物。
  - Rust 侧通过 `NativeLibrary` P/Invoke 调用本仓库 `cargo build -p sts2-ffi --release` 编出的 `libsts2_combat_rs.dylib`，用其中的 `sts2_rs_step_oracle` / `sts2_rs_free_buffer`。也可以每一步启动一次 `sts2 step` 进程，但更慢。
- 代码量：csproj 约 60 行，对拍器约 400-600 行。
- 每一步的流程（以真游戏为锚，每步重新对齐，避免误差累积）：
  1. 在当前边界抓取 `S_k`，并入元数据，得到 JSON。
  2. 把 `S_k` 和动作 `a` 交给 Rust step，得到 `R_{k+1}`。
  3. 真游戏用 `RunRealCombatAction` 执行 `a`，再抓取 `S_{k+1}`。
  4. 对 `R_{k+1}` 和 `S_{k+1}` 做规范化后比较。
- 第 0 步先跑一次 `actions=[]` 的导入-导出往返，用来摸清哪些字段本来就不可往返。
- 动作来源：可以照搬 HotKernel 主导的选法，也可以从 Rust 的 `NeedsChoice` 候选里选。选牌时把 Rust 候选柄映射到 `S_k` 里的牌堆位置，再取对应的真实 `CardModel`，回填给自定义的 `ICardSelector`。
- 比较的字段：
  - 胜负结局
  - 玩家：HP、MaxHP、格挡、能量、星、回合号、各牌堆序列（牌 ID、升级、费用相关字段）、药水槽、球
  - 每个生物：HP、格挡、能力（ID、层数）、怪物的 `CurrentStateId/NextMoveId`
  - `runRngs`/`playerRngs` 的计数器与状态字，以及 `roundNumber`、`currentSide`
- 已知或预计不可比的字段：
  - 柄号，以及所有引用柄的字段：`*Handles`、`ApplierCreatureHandle`、`CloneOfHandle`、`DeckCardHandle`，需要规范化
  - `nextCreatureId`
  - `damageHistory/semanticHistory` 的具体编号
  - `PriorBattleHpLost`
  - `FloorAddedToDeck`
  - `effectiveMaxEnergy`：只有 step 的导出带这个字段
  - Rust 新生成的牌在 `S_k` 里没有对应柄
  - `act_index/map_*` 相关效果
  - 以上都要在第 0 步往返时实测确认
- 风险：抓取器在宿主内从没被调用过（仓库里唯一的调用点是 `SolverController.cs:4023`），所以第一次跑起来可能会遇到 `live_capture_error`。
