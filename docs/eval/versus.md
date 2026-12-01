# 原版 C# 求解器 vs Rust 求解器：同局面、同时间预算的路线质量对比（2026-11-30）

问题：同一批真游戏局面、同样的时间预算与并行度，上游模组 1.0.6 的 C# 求解器（`HotKernel` + `HotSearchCoordinator`）和 Rust 求解器（`sts2-kernel` + `sts2-search`，与上游发布的 Rust 内核逐字相同）谁找到的路线更好。

接线在 `tools/lockstep-host/VersusRunner.cs`（宿主的 `--versus` 模式）、`sts2-cli/src/solve_host.rs`（`sts2 solve-host`），汇总脚本 `tools/lockstep-host/versus_report.py`。原始结果在 `target/lockstep/versus-t{1,5,30}/results.jsonl`，汇总 `target/versus/summary.json`。

除标「推断」处外都是实测。

## 1. 结论

- **三档时间下 C# 都略好于 Rust**。46 场两边都有裁判结局的同场对比，生产配置的 Rust 比 C# 折算终局生命合计少 42（1 秒）、40（5 秒）、40（30 秒）；逐场是 Rust 好 4–5 场、C# 好 7 场、其余 34–35 场相同。胜场两边相同（45/46，唯一的负场两边都输）。
- **「给足时间」档（30 秒）全部 50 场两边都是自然搜完**（没有一场撞时间上限），结果与 5 秒档逐场逐字相同（胜负、终局生命、用药、步数），说明这组结论不受机器负载影响：Rust 生产配置 −40（4 好 / 7 差 / 35 同），我们的「最佳配置」−70（4 好 / 7 差 / 35 同）。
- **Rust 快得多**：30 秒档求解耗时中位数 C# 214 ms、Rust 生产 44 ms、Rust 最佳 39 ms；50 场合计 C# 33.1 s、Rust 生产 8.3 s。
- **Rust 有 4/50 场拿不到可用路线**（游戏里会回退到 C#）：2 场内核不支持（`projection_unsupported`），1 场偷窃遭遇按设计不交给 Rust，1 场路线被 C# 回放拒绝。
- 1 秒档 C# 有 11 场撞时间上限、Rust 生产 3 场；这一档 C# 受时间影响更大，但合计仍略好。1 秒、5 秒两档是在高负载下测的初步数字（见第 6 节），需要在机器空闲时重跑。

## 2. 结果表

种子 4026，`FuzzScenarioGenerator` 50 场（与锁步对拍同一批），并行度 4。「同场」只算两边都有裁判结局的 46 场；「游戏内」把 Rust 没被采纳的 4 场换成同场 C# 的结果（游戏里会回退到 C#）。折算终局生命 = 终局生命 − 9 × 用药瓶数，没打赢记 −9 × 开战持有瓶数（`docs/eval/reference-table-v1.md`）。

| 时间 | 配置 | 胜（46 场） | 折算合计（46 场） | 同场 Rust 好 / C# 好 / 相同 | 差值 Rust−C# | 游戏内折算（50 场） | 被拒/失败 | 撞时限 | 求解耗时中位 ms |
|---|---|---|---|---|---|---|---|---|---|
| 1 s | C# | 45 | 3883 | — | — | 4243 | 0 | 11 | 231 |
| 1 s | Rust 生产 | 45 | 3841 | 5 / 7 / 34 | −42 | 4201 | 4 | 3 | 49 |
| 1 s | Rust 最佳 | 45 | 3833 | 5 / 7 / 34 | −50 | 4193 | 4 | 0 | 44 |
| 5 s | C# | 45 | 3903 | — | — | 4263 | 0 | 1 | 223 |
| 5 s | Rust 生产 | 45 | 3863 | 4 / 7 / 35 | −40 | 4223 | 4 | 0 | 49 |
| 5 s | Rust 最佳 | 45 | 3833 | 4 / 7 / 35 | −70 | 4193 | 4 | 0 | 49 |
| 30 s | C# | 45 | 3903 | — | — | 4263 | 0 | 0 | 214 |
| 30 s | Rust 生产 | 45 | 3863 | 4 / 7 / 35 | −40 | 4223 | 4 | 0 | 44 |
| 30 s | Rust 最佳 | 45 | 3833 | 4 / 7 / 35 | −70 | 4193 | 4 | 0 | 39 |

分组（Rust 生产 vs C#，同场）：

| 时间 | 两边都自然搜完 | 至少一边撞时限 |
|---|---|---|
| 1 s | 36 场：2 好 / 4 差 / 30 同，−16 | 10 场：3 好 / 3 差 / 4 同，−26 |
| 5 s | 45 场：4 好 / 6 差 / 35 同，−14 | 1 场（`sweep_000`，C# 撞限）：C# 好 26 |
| 30 s | 46 场：4 好 / 7 差 / 35 同，−40 | 0 |

- 撞时限：本方报告的求解耗时 ≥ 0.95 × 预算；C# 另把 `Snapshot.BoundaryReason == TimeLimit` 也算（1 秒档这两条判据给出同样的 11 场）。
- 耗时最慢的几场（30 秒档）：C# `sweep_000` 6949 ms、`sweep_009` 3146 ms、`synergy_027` 2479 ms；Rust 生产 `sweep_000` 1766 ms、`sweep_006` 1029 ms、`synergy_027` 825 ms。
- 展开节点（仅供参考，两边节点含义不同）：30 秒档中位数 C# 33 808、Rust 生产 8 896、Rust 最佳 8 222；合计 261 万 / 123 万 / 84 万。

### 差距最大的场（30 秒档，自然搜完；格子为 胜/终局生命/用药/折算）

| 场 | 角色 | 遭遇 | C# | Rust 生产 | Rust 最佳 |
|---|---|---|---|---|---|
| `sweep_000` | 铁甲战士 | THE_INSATIABLE_BOSS | 胜/78/0/78（9 回合） | 胜/70/2/52（6 回合） | 胜/48/2/30（7 回合） |
| `sweep_004` | 亡灵契约师 | SEWER_CLAM_NORMAL | 胜/90/0/90 | 胜/90/1/81 | 同生产 |
| `sweep_015` | 储君 | HUNTER_KILLER_NORMAL | 胜/87/1/78 | 胜/87/0/87 | 同生产 |
| `synergy_027` | 铁甲战士 | INFESTED_PRISMS_ELITE | 胜/95/2/77 | 胜/95/1/86 | 胜/87/1/78 |
| `synergy_033` | 静默猎手 | FUZZY_WURM_CRAWLER_WEAK | 胜/79/2/61 | 胜/79/3/52 | 同生产 |
| `sweep_019` | 静默猎手 | MECHA_KNIGHT_ELITE | 胜/45/3/18 | 胜/28/2/10 | 同生产 |

差距主要来自两类：一是首领战 `sweep_000` 一场（C# 慢慢打 9 回合不喝药，Rust 6–7 回合喝 2 瓶），占生产配置差值的 26/40；二是「多喝或少喝一瓶药、生命相同」的 ±9 场，两边互有胜负。角色名用官方中文；遭遇是 ID（中文名未逐一核对）。

## 3. 上游生产配置给 Rust 的策略

上游模组在游戏里默认启用 Rust 内核（`SolverSettingsData.UseRustCombatKernel` 默认 `true`，只有 LiveAutoPilot 模式会关）。默认设置下 `InCombatRustKernelPolicyMapper.TryBuildPolicy` 构造的策略（实测请求，`target/lockstep/versus-t1/policy-prod-f00.json`），经 `host_wire.rs` 的 `map_policy` 后与 `SearchPolicy::default()` 不同的字段：

| 字段 | 默认 | 生产 | 来源 |
|---|---|---|---|
| `use_beam_width_portfolio` | false | **true** | `= AdaptiveEscalationEnabled`（默认 true），即「自适应分级」 |
| `beam_width` | 60 | 96 | 模组默认档 `SolverSearchProfile.Default` |
| `max_nodes` | 120 000 | 150 000 | 同上。W=96 且 15 万节点正好满足 Rust 自适应启用第 3 级的条件 |
| `max_card_branches_per_node` | 32 | 64 | 同上 |
| `time_budget_ms` | 120 000 | T（= 设置「最长求解秒数」× 1000） | 自适应开启时取 `MaxCombatSolveSeconds` |
| `max_degree_of_parallelism` | 1 | 设置的并行度（本次 4） | |
| `allow_random_cards` | false | true | `map_policy` 固定写 true |
| `max_turns` | 16 | 普通 28、首领 40 | `map_policy` 按房间类型 |

其余（药水 Smart、可接受掉血 0 且到达即停、遗物策略开、新颖度/早期回合/首领节奏都关、牌堆/手牌选择分支 18/24）与默认相同。所以生产配置本来就是 POLICY-LAB 的「自适应分级」，只是 W=96、节点 15 万、多一个第 3 级。

**我们的最佳配置**取 POLICY-LAB 实测最好的「自适应 W=90、节点 200 万」（在生产请求上只改 `beamWidth`、`maxExpandedNodes`）。在这批场景上它**比生产配置差**：30 秒档同场 −70 vs −40，`sweep_000` 差 22（30 vs 52），`synergy_027` 差 8（87 vs 95 生命，都用 1 瓶）；其余 44 场相同。推断：W=90 不满足第 3 级的启用条件（要求 W=96 且 15 万节点），少了第 3 级；节点合计也从 123 万降到 84 万。POLICY-LAB 的结论（在社区语料 64 根上 W=90 最好）在这批随机生成的场景上没有复现。

## 4. 被拒绝与自称不一致

| 场 | 生产配置 | 最佳配置 |
|---|---|---|
| `sweep_007` 静默猎手 / FOGMOG_NORMAL | 失败 `projection_unsupported`：`unsupported PotionAutoplayChoice: CARD.PHOTON_CUT` | 同左 |
| `synergy_037` | 失败 `projection_unsupported`：`unsupported PotionAutoplayChoice: CARD.SURVIVOR` | 同左 |
| `synergy_030` 偷窃遭遇 | 没有请求：`TryBuildPolicy` 返回「TheftPolicy 'PreserveResources' routes to HotKernel」，游戏里也直接用 C#（设计如此，不是缺陷） | 同左 |
| `sweep_010` 亡灵契约师 / LOUSE_PROGENITOR_NORMAL | **被 Materializer 拒绝** `replay_state_divergence`：第 30 步击杀不一致（Rust 没杀死、HotKernel 杀死了 1 号敌人）。自称胜/88，裁判自回放在第 31 步之前战斗已结束（`replay_after_terminal`），终局胜/89 | **被拒绝** `replay_action_illegal`：第 18 步要打的 SCAVENGE 不在 HotKernel 手牌里。自称胜/88，裁判回放中断 |

- 三档结果相同（4 场，每档都一样）。
- 被采纳的路线里，Rust 自称结局与裁判结局不一致的：0 场。这是 Materializer 的终局一致性检查保证的（不一致就会被拒）；另外自回放的结局与 Materializer 物化出的结局逐场相同（胜负、生命、用药）。
- `sweep_010` 是锁步对拍里已知会发散的场（`docs/known-issues.md` 护臂 Vambrace 一节就是用这一场实测的）；推断这次的拒绝也是同一类内核问题导致路线在 C# 上走岔。

## 5. 接线

- **根**：`--versus` 沿用 `FuzzScenarioGenerator.Generate(50, 4026, "all", 30)` 与 `RealCombatDriver.StartCombat`，开战后第一个玩家回合可操作时取根，真游戏不执行任何动作。每个求解前都重新 `CombatRootSnapshot.Capture` 一次（局面不变，避免求解器改动共享对象）。
- **设置**：`SolverSettings.ApplyForTesting(new SolverSettingsData { MaxCombatSolveSeconds = T, SearchMaxDegreeOfParallelism = 4, ... })`，其余全是模组默认值；不开无人测试会话，所以 `FixedSearchBudget=false`、没有预算覆盖（运行日志里打印核对过）。这与上游离线宿主自己的批跑口径（`FixedBudget=true` + `BudgetOverrideMilliseconds`）不同，是游戏内的口径。
- **C#**：`SolverController.CaptureSearchPolicy` → `CombatRootSnapshot.Capture(state, PredictPotionReward, PotionThresholds)` → `HotSearchCoordinator.Solve`，与 `SolverController` 游戏内调用一致（不含它前面的路线缓存）。
- **Rust**：照 `SolverController.PrepareInCombatRustKernel / TrySolveWithRustKernel` 逐字段构造 `RustKernelRequestDto`（`TryBuildPolicy`、`InCombatLiveStateCapturer.Capture/CaptureHostMetadata`、`overallTimeout = 预算 + 5 s`），用 `RustKernelAbi.JsonOptions` 序列化（同 Bridge），子进程 `sts2 solve-host` 直接调 `host_wire::solve_in_combat_host_v1_json`；响应用 `RustKernelWireValidator.DeserializeAndValidateResponse` 解析，再用 `InCombatRustKernelResultMaterializer.TryMaterialize` 回放并物化。
- **裁判**：C# 路线取 `SolverResult`（本来就在 HotKernel 上算出）；Rust 路线取 Materializer 物化出的 `SolverResult`。两边的胜负、终局生命、用药数（`SolverResult.PotionCount`）、步数、回合数都读同一套字段。另对每条 Rust 路线在 HotKernel 上自回放一遍（借用 Materializer 的私有动作/选牌解析，反射调用），给被拒绝的路线也拿到结局。
- **顺序与计时**：每场三方紧挨着跑，偶数场 C# → Rust 生产 → Rust 最佳，奇数场倒序；每次求解前 `GC.Collect`。求解耗时用各自内部报告：C# `SolverResult.TotalSearchElapsed`，Rust `result.searchElapsedMilliseconds`；同时记外部墙钟（C# 调用前后，Rust 子进程启停，后者含进程启动与 JSON 读写，中位数比内部耗时多约 40 ms）。

**近似与不一致之处**

1. 没做游戏内的 Rust 准入检查 `InCombatRustKernelEligibility.AssessHostEligibility`：离线宿主里调它会段错误（实测退出码 139；推断是 RitsuLib `GetMaxHandSize` 或 `ReleaseInfoManager` 走到 Godot 原生调用）。本该被准入排除的场次这里照样交给 Rust（本批是否有这样的场：不知道）。
2. 传输方式：游戏里是进程内 C ABI，这里是子进程；不传取消令牌和进度回调。求解入口与请求/响应 JSON 相同。
3. 「游戏内」视角的回退：游戏里 Rust 失败后 C# 只用剩余时间（`预算 − 已用`，至少 250 ms），这里直接用同场 C# 拿满预算的结果，对 Rust 失败场略偏乐观。
4. 只比开战第一回合的一次求解出的整场路线；游戏里每回合会重新求解（并有路线缓存），整场实际打法可能不同。
5. 用药数用 `SolverResult.PotionCount`，与 REFERENCE 文档的「max(UsePotion 条数, 药水栏净减少)」不完全同源；自回放按后者算，与 Materializer 的数逐场相同。

## 6. 负载、存档安全与局限

- 负载（`uptime`，1/5/15 分钟）：1 秒档前 12.85 / 9.41 / 8.30、后 9.90 / 9.16 / 8.27；5 秒档前 8.67 / 8.94 / 8.23、后 9.88 / 9.20 / 8.38；30 秒档前 9.29 / 9.10 / 8.35、后 9.11 / 9.14 / 8.41（12 核，同时有其它代理在编译和跑测试）。三档墙钟 47 s / 61 s / 60 s。各档只跑了一遍。
- 存档安全：三档与冒烟运行都用 `run.sh` 前后比对存档目录（4921 项）、游戏 mods 目录（503 项）、CombatSolver/Sentry 用户目录（74 项），全部无差异；每次运行前 `pgrep -x SlayTheSpire2` 无进程。
- 局限：
  - 场景是 `FuzzScenarioGenerator` 随机生成的阵容（多为第 1 回合满血、偏简单：C# 49/50 胜，35 场三方结果相同），不是真实对局；区分度低。
  - 50 场样本小，差值主要由 `sweep_000` 一场和几场 ±9 的药决定，换一批场景结论可能翻转。
  - 1 秒、5 秒档在高负载下测，耗时与撞时限的场有噪声；30 秒档全部自然搜完，不受负载影响（5 秒档与 30 秒档逐场相同也印证了两边在自然搜完时都是确定性的）。
  - 裁判是 C# 内核，对 C# 有主场优势：C# 路线不存在被拒绝的问题，Rust 内核与 C# 内核的任何差异都只会让 Rust 吃亏。
  - Rust 内核带着已知问题（`docs/known-issues.md`，另一分支在修），`sweep_010` 的拒绝推断与此有关。
