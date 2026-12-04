# 整局外壳（Step 1 正式外壳）（2026-12-01）

分支 `tools/laplace-host-shell`（从 `main` 拉出）。规格是 `plan/step1-plan.md`，另按 `plan/step2-design.md`「对 Step 1 与内核的新增要求」补了静态目录、批量 `peek`、日志字段、预留命令；中途协调者转来的三件事（代码归属、快照可跨进程、Python 包位置）与恐惧模式审计的要求也按下面写的做了。

标注：「实测」是本轮运行的输出；「读码」是读反编译源码确认的；「推断」是没有验证的判断。**本轮后半段机器拔了电源、用电池供电（可能进入低电量模式），下面所有耗时与吞吐只当量级，不据此下结论**；同机另有两个任务在跑。

## 0. 做到哪（按任务次序）

| 条 | 状态 |
|---|---|
| 1 长驻进程与协议 | **完成**。全部命令可用；`resolve_combat_skip` 预留（返回 `not_implemented`）。去掉了静默判定的固定等待（第 2 节）。 |
| 2 观测与合法动作 | **基本完成**。观测无损（官方存档整份 + 摘要 + 界面内容 + 全知信息）；各界面的动作枚举与界面才执行的硬约束见第 4 节；5 个事件已逐个处理（第 4.4 节）。不支持的路线列在第 10 节。 |
| 3 测试模式四处分支 | 三选一卡包、开局选幕与首领替换、死亡补回 `OnEnded` **已改成正式行为**；滚石**只读码调查**，宿主保持测试模式行为，没有做最小场景实测（第 5 节）。 |
| 4 日志 | **完成**（第 7 节）。 |
| 5 Python 驱动与自检 | **完成**。三个自检（快照一致性含跨进程、`peek` 一致性、协议健壮性）都能单独跑、都通过（第 8 节）。位置按协调者要求放在 `python/laplace/`。 |
| 6 静态目录 | 卡牌 / 遗物 / 药水 / 遭遇 / 事件的 ID、类型、稀有度、费用、卡池、关键字、可升级次数；**基础数值与逐级升级后的数值（2026-12-01 补）**；数值写死在代码里的遗物 / 药水与只改代码分支的升级读不到（第 9 节）。 |
| 7 验收跑 | 按协调者的调整**只跑了小样**：标准模式 6 角色 × 3 种子（18 局）、恐惧模式 6 角色 × 1 种子，并发 2 进程；没有跑 120 局、没有跑同进程 100 局以上的内存曲线（第 11 节）。 |

## 1. 代码与来源

| 位置 | 内容 |
|---|---|
| `tools/laplace-host/ShellProgram.cs` | 入口：`serve`（协议循环）、`catalog`（离线导出）；`ShellServer` 处理每个命令、结构化错误 |
| `ShellDriver.cs` | 一局的驱动：开局、泵、界面识别、全部合法动作、执行、整局结束处理 |
| `ShellPeek.cs` | `peek` 与进房快照 + 房内动作重放 |
| `ShellCombat.cs` | `solve_combat`：抓根 → 常驻句柄求解 → `route_trace` → 回放 → 终局比较 → 发散重解；战斗日志 |
| `ShellObservation.cs` | 观测 |
| `ShellSnapshot.cs` | 快照 / 恢复 / 指纹 / 跨进程导出导入（`RunSnapshot`） |
| `ShellHost.cs` | 进程级引导、启动时进度状态、[ERROR] 计数、写盘兜底拦截（`ShellWriteGuard`）、进房快照钩子 |
| `ShellLogs.cs`、`ShellCatalog.cs` | 日志、静态目录 |
| `Core/BorrowedAlphaDefect.cs` | 无头补丁：原生调用陷阱、`StringName` / `NodePath` 置空、测试模式正式分支、战斗奖励与宝箱遗物流程、可走地图点（改编自 AlphaDefect，MIT） |
| `Core/ShellScreens.cs` | 决策点挂起（卡牌奖励 / 三选一卡包 / Crystal Sphere 的假界面，改编自 AlphaDefect `FakeScreens.cs`；选牌上下文记录）、事件界面调用置空（`EventUiStub`） |
| `RustKernelBridge.cs` | 第一块的内核桥，未改 |
| `python/laplace/host_client/` | `client.py`（协议客户端）、`guard.py`（游戏进程检查 + 存档目录比对）、`runner.py`（多进程跑多局） |
| `python/laplace/policies/simple.py` | 简单局外策略（规则写在文件头） |
| `python/laplace/checks/` | `protocol_robustness.py`、`snapshot_consistency.py`、`peek_consistency.py`、`batch_report.py` |

**代码归属（按协调者转来的架构评审）**：

- 不再链接 `tools/laplace-host-spike/`，也不再用 Harmony 拦截本仓库自己的方法（第一块拦 `SpikeFight` 的做法已删）。从摸底拷来成为正式版本的：`BorrowedAlphaDefect.cs`（→ `Core/`，类名 `Spike*` → `Shell*`）、`RunSnapshot`（→ `ShellSnapshot.cs`）、`SmokeWriteGuard`（→ `ShellWriteGuard`，加了 `SaveProgressFile`）、`RunShell` 的局外驱动（重写成决策点模型 `ShellDriver`）、`SmokeFight` 的发散重解与 `LaplaceCombat` 的进程内闭环（合并成 `ShellCombat.cs`）、`SpikeCombat.WaitPlayable`（→ `ShellDriver.CombatPlayable`）。第一块的 `LaplaceHostProgram.cs`、`LaplaceCombat.cs`、`RunGuards.cs`、`StaticCensus.cs`、`compare_runs.py` 删除。
- 「通用逻辑集中」**只做了一部分**：`Core/` 里是无头补丁与决策点挂起；快照（`ShellSnapshot.cs`）与战斗闭环（`ShellCombat.cs`）还在顶层，而且反向引用了 `ShellDriver`（恢复要用驱动的泵、战斗闭环读驱动的局信息）。命名空间仍是 `OfflineSearchHarness`：战斗闭环是 `partial class RustLockstepFuzzer`，借用对拍器的私有工具，必须同名同命名空间。留给抽类库的任务。
- 对 `tools/lockstep-host/` 仍是 `<Compile Include>` 链接全部 `*.cs`（那边不能改）。实际用到的：`RustLockstepFuzzer` 的 `TryCaptureJson`、`MapRouteAction`、`RouteCardSelector`、`RustWindow` / `RustPick` / `RustCardIdentity` / `IndexRustCards`（`RouteReplay.cs`、`PickMapping.cs`）、`CompareTerminalSummary` / `LiveTerminalExtra` / `RunRngCounters` / `PlayerRngCounters`（`LockstepTerminal.cs`）、`PatchCombatEnd` 与 `_endSnapshot` / `_endExtra` / `_endWatchPlayer` / `_genPotions`、`InitReplayModLogger`、`Stats`（`LockstepProgram.cs` 等）。上游 `OfflineSearchHarness/*.cs` 也全链接（`GameBootstrap`、`MainLoopContext`、`RealCombatDriver`）。

## 2. 协议

进程：`dotnet OfflineSearchHarness.dll serve --lib <libsts2_combat_rs.dylib> --repo <仓库根> [--logs <游戏日志目录>]`。标准输入每行一个 JSON 命令，标准输出每行一个 JSON 响应（一问一答，`id` 原样带回）；日志全部走标准错误（`Console.Out` 也被重定向到标准错误）。启动后先输出一行 `{"id":null,"ok":true,"event":"ready","bootMs":…}`。一进程同一时刻一局，可以先后 `reset` 多局；一进程一个常驻句柄。

通用：请求 `{"id":…, "cmd":"…", …}`；成功 `{"id","ok":true,"ms",…}`；失败 `{"id","ok":false,"error":{"code","message"},"ms"}`。

| 命令 | 请求字段 | 响应字段 |
|---|---|---|
| `reset` | `character`（6 个：IRONCLAD SILENT DEFECT REGENT NECROBINDER FOOL）、`seed`、`ascension`（缺省 10）、`game_mode`（Standard / Dread）、`run_id`?、`log_dir`?、`include_save`（缺省 true，观测里带整份官方存档）、`pricing_tag`?（只记进尾记） | `run_id`、`observation`、`legal_actions`、`screen`、`obsMs` |
| `step` | `action`（语义键）或 `index`（上一次合法动作列表的下标）、`extra`?（原样记进轨迹） | 新的 `observation` / `legal_actions` / `screen`、`stepMs`、`aborted`? |
| `solve_combat` | `preset`（`auto` = 普通战 fast-normal、精英 prod、首领 prod-boss；或 `tools/policy-lab/policies/` 下的文件名；或 `custom`）、`policy`?（custom 时整份，否则按键覆盖）、`pricing`?（设成策略的 `pricing`）、`dop`（缺省 1）、`max_resolves`（缺省 3）、`victory_pool`?（缺省 false，第 7 节）、`victory_pool_limit`?（缺省用句柄的 32）、`return_route`?（缺省 false，第 7.1 节）、`cached_route`?（第 7.1 节）、`select_mode`?（`pause` 缺省 / `push`，第 7.2 节）、`extra`? | `combat_log`（第 7 节）+ 新的观测与合法动作 |
| `snapshot` | `slot`?、`export`?（true 时把快照序列化成 `data` 返回） | `slot`、`bytes`、`snapshotMs`、`data`? |
| `restore` | `slot`，或 `data`（另一个外壳进程导出的快照，可以在没 reset 过的新进程里直接恢复）、`run_id`?、`include_save`?（同 reset；不给就沿用，没 reset 过的进程缺省 true） | 新的观测与合法动作、`restoreMs` |
| `drop` | `slot` | `slot` |
| `close_logs` | —（2026-12-02 起，第 16 节） | `closed`（之前是否开着日志） |
| `peek` | `queries`：数组，每项 `{"kind":…}`，见第 6 节 | `results`、`restoredIdentical`、`peekMs` |
| `observe` / `legal_actions` | — | `observation` / `legal_actions`、`screen` |
| `fingerprint` | — | 整份存档指纹（自检用） |
| `catalog` | `out` | 输出路径 |
| `stats` | `gc`? | 常驻集、托管堆、句柄信息、分项计时、[ERROR] / [WARN] 行数、写盘拦截次数 |
| `resolve_combat_skip` | — | 错误 `not_implemented`（预留） |
| `debug_enter_event` / `debug_enter_room` / `debug_grant_relic` / `debug_grant_card` / `debug_win_combat` / `debug_grant_gold` / `debug_offer_rewards` / `debug_stall_turn_loop` | 见第 8.1 节（**只用于测试**） | 新的观测与合法动作、`debug`、`debugMs` |
| `quit` | — | 退出 |

响应里有 `aborted`（中止原因）时同时带 `abort_category`（中止类别，同尾记 `abort_category`、观测 `end.abortCategory`；2026-12-02 起 reset / restore / step / solve_combat / 调试命令 / peek 的响应都带）。中止类别：`game_error`、`combat`、`internal_error`、`peek_restore_failed`、`peek_restore_mismatch`，以及 2026-12-02 新增的 `combat_not_started`、`stale_turn_loop`（第 6.1 节）。

错误码：`bad_json`、`bad_request`、`unknown_command`、`no_run`、`illegal_action`、`wrong_screen`、`pending_combat`（待解战斗时用了 `step`）、`game_over`、`run_aborted`、`illegal_snapshot_point`、`no_such_slot`、`peek_unsupported`、`not_implemented`、`stuck`（60 秒内没到决策点）、`internal_error`（同时把这一局标为中止）。

恐惧模式：进阶固定 10，传别的进阶报 `bad_request`（游戏代码本身不拦，约束只在开局界面上）；不加修饰。

## 3. 泵与「没有固定等待」

所有续延在 `MainLoopContext` 上同步泵。`ShellDriver.Pump` 每轮先把队列排空；满足下面任一条件且再排一次也为空就返回：有挂起的决策点（选牌 / 卡牌奖励 / 卡包 / 奖励组 / Crystal Sphere）、整局结束、或「动作任务完成 + 不在换房间 + （战斗中：到了玩家可操作的边界；否则：动作执行器空闲）」。只有条件不满足、队列又空时才 `PumpOnce(1)` 等线程池续延投递回来。摸底的「连续 4 次空泵、每次等 1 ms」地板已去掉（实测：标准模式小样里局外步合计中位约 0.1 s / 局，见第 11 节）。

Amalgamator 的 `Task.Delay(300)` 在事件转写里换成已完成的任务（第 4.4 节）；其它逻辑层的 `Task.Delay` 只在测试模式的暂停循环、`GodotTimerTask` 等处，不在局外决策路径上。

## 4. 观测与合法动作

### 4.1 观测

`observation`：`formatVersion`（=1，唯一的编号）、`runId`、`step`、`screenKind`；`run`（角色、种子、进阶、游戏模式、幕、幕 ID 列表、总层 / 本幕层、**当前领域 `dominion`**（恐惧模式，首领战里为空）、房间）；`player`（生命、最大生命、金币、牌组（ID、升级次数、类型、稀有度、附魔与层数、苦难、永久成长值 `growth`）、遗物（`{id, stack, counter, counters}`：层数与跨战计数，第 7 节）、药水栏，以及 `saved` = 官方存档里整份玩家：牌的私有数值、遗物计数字段、玩家级随机数流、概率状态、遗物袋）；`map`（当前幕全部节点、连线、已走过的点、当前位置、首领点）；`rng`（12 条跑局级 + 4 条玩家级流的计数）；`omniscient`（三幕的普通 / 精英遭遇队列与已访问数、事件队列与已访问数、首领 / 第二首领、先古之民、**该幕领域 `dominion`**；**三幕领域序列 `dominions`**；玩家与共享遗物袋）；`screen`（当前界面的内容，见下）；`end`（整局结束后）；`save`（`include_save` 时：整份 `SerializableRun`，读档能完整重建这一局，是无损的部分）。

**领域序列**（`omniscient.dominions`，2026-12-01 补）：恐惧模式下是 3 项的数组，第 i 项是第 i 幕的领域，取该幕 `(SecondBossEncounter ?? BossEncounter).GetDominion()`（与 `DreadRunModel.ApplyCurrentDominion` 进幕时的取法相同；第 3 幕双首领时取第二只首领的领域），开局就能确定、每步重算；`omniscient.acts[i].dominion` 是同一个值。标准模式为空数组（`acts[i].dominion` 为 null）。与 `run.dominion`（当前生效的领域，首领战里为空）不同。实测：`IRONCLAD:D1` 恐惧模式开局 `["SOUL_FYSH_DOMINION","KNOWLEDGE_DEMON_DOMINION","QUEEN_DOMINION"]`，第一幕 `run.dominion` 与第 1 项相同。

**先古之民选项预告**（`omniscient.acts[i].ancientOptions`，2026-12-04 补，代码 `tools/laplace-host/ShellAncient.cs`）：本幕及以后各幕（已过去的幕为 null）的先古之民事件将会给出的初始选项 `{event, options: [{textKey, relic}]}`（`relic` = 选项给的遗物 ID，不给遗物的选项为 null；被遗物挡掉时 `{blocked: true, options: []}`；出错时 `{error}`）。做法与进房相同：先古之民 `ToMutable`、`Owner` = 本局玩家、事件随机数按 `EventModel.BeginEvent` 的公式（局种子 + 玩家位 + 事件 ID 哈希）新建，再调它的 `GenerateInitialOptions`；不进房、不回血；生成时会碰到的局内随机数流（DARV 的 DUSTY_TOME 用玩家 Rewards 流）先记下、生成完恢复。随机数只由种子决定，但部分选项池看当前牌组 / 遗物，所以给的是「按当前牌组与遗物，现在进去会看到的选项」。自检 `python3 -m laplace.checks.ancient_options`：恐惧模式 DEFECT 3 颗种子 × 2 条路线，进房前最后一份观测的预告与实际选项 13/13 相同、开局第一份观测的 12/13 相同（差的那次是第三幕 DARV：中途拿到的遗物改变了可选池）、同种子两条路线实际选项 6/6 相同、「指纹 → observe → 指纹」24/24 逐字相同。

### 4.2 界面与动作（语义键）

| 界面 `screen` | 内容 | 动作键 |
|---|---|---|
| `map` | 可走点 | `map:<列>,<行>`；`Hook.ShouldProceedToNextMapPoint` 为假时没有动作 |
| `event` | 事件 ID、各选项（文本键、是否锁、是否「继续」类） | `event:<下标>:<文本键>`（锁住的不出现） |
| `fake_merchant` | 货架 | `fake_merchant:buy:<下标>:<物品>`、`fake_merchant:leave` |
| `rest_site` | 选项与是否可用 | `rest:<下标>:<选项ID>`（可用的）；**选成功一次之后**才有 `rest:leave`（同 `NRestSiteRoom` 的继续按钮）；剩余选项能继续选（`Hook.ShouldDisableRemainingRestSiteOptions` 为假时） |
| `shop` | 货架（牌 / 遗物 / 药水 / 删牌，价格、是否在架、买不买得起） | `shop:buy:<下标>:<物品>`（在架、买得起；药水要有空槽；删牌要 `ShouldAllowMerchantCardRemoval`）、`shop:leave` |
| `treasure` | 遗物 | 先 `treasure:open`（发金币与额外奖励）；再 `treasure:pick:<下标>:<遗物>` 或 `treasure:skip`（没有遗物时是 `treasure:leave`） |
| `rewards` | 奖励组（栈顶）各项、是否终结组、是否不许跳过 | `reward:take:<下标>:<种类>`（关联奖励组的子项 `reward:take:<下标>.<子下标>:<种类>`）；药水栏满且有药水奖励时 `potion:discard:<栏>:<药水>`；`reward:proceed` |
| `card_reward` | 牌、备选项 | `card_reward:pick:<下标>:<牌>`、`card_reward:alt:<选项ID>`（Skip、REROLL、遗物加的选项） |
| `card_select` | 候选牌、最少 / 最多、上下文（来源方法 `kind`、发起选择的模型 `source`（2026-12-02 补：`FromXxx` 的 `source` 参数，或选择上下文里最近涉及的模型 / 钩子来源，如遗物、能力、牌；拿不到为 null）、可取消、能否跳过）、已选 | 最多 1 张：`card_select:pick:<下标>:<牌>`，允许空选时 `card_select:none` / `card_select:cancel`；多张：`card_select:add:<下标>:<牌>` 逐张加，再 `card_select:confirm` |
| `choose_bundle` | 各卡包的牌 | `bundle:pick:<下标>`，能跳过时 `bundle:skip` |
| `crystal_sphere` | 剩余占卜次数、当前工具、雾格 | `crystal:tool:big|small`、`crystal:click:<x>,<y>`（只对仍被雾遮住的格子） |
| `combat` | 遭遇、是否可操作 | 无 `step` 动作；合法动作列表里放一个提示项 `combat:solve`（用 `solve_combat`） |
| `game_over` / `aborted` | — | 无 |

开战期间的选牌（开战遗物挑牌、知识恶魔领域的开局二选一等，发生在抓战斗状态之前）也作为 `card_select` 暴露给调用方（上下文 `inCombat: true`），不再由占位选牌器替求解器选第一项。

### 4.3 只靠界面执行的约束（审计第 2 部分）补成的硬规则

- 不许跳过的奖励组（`RewardsSet.DisallowSkipping`，如 NeowsBones）：还有没领的项时不出现 `reward:proceed`。
- 三选一（`FromChooseACardScreen`）选牌器路径恒为最少 0：`canSkip` 为假时最少改成 1，不出现「不选」。
- 可取消的选牌（`CardSelectorPrefs.Cancelable`）出现 `cancel`；不可取消且最少 > 0 时没有空选。
- 领奖顺序由调用方决定（逐项领），卡牌奖励的「打开后跳过」（`card_reward:alt:Skip`，奖励按钮保留、可以再打开）与「不打开」（直接 `reward:proceed`）区分开。
- 非终结奖励组全部领完时自动关闭（`NRewardsScreen.UpdateScreenState`）；终结组领完还要 `reward:proceed`；首领 / 双首领第一只 / 普通房的继续分支照 `NRewardsScreen.OnProceedButtonPressed`。
- 药水栏满时药水奖励不出现（正式游戏里点了也领不到），改为出现丢药水。
- 展示奖励组时对每项调 `MarkContentAsSeen`（同 `NRewardsScreen`，只写进度）。
- 战斗奖励推迟到下一次泵发放（审计 D7：正式游戏在 `CombatEnded` 之后才发）。

### 4.4 冒烟里的 5 个事件

| 事件 | 原因（读码） | 处理 |
|---|---|---|
| CRYSTAL_SPHERE | `PlayMinigame` 调 `NCrystalSphereScreen.ShowScreen`，小游戏完全由界面驱动 | 接管 `ShowScreen`，变成 `crystal_sphere` 决策点：选工具、点雾格（`CellClicked`），次数用完后原版发奖励（`DoLocalCrystalSphereRewards` → 奖励组） |
| AMALGAMATOR | 合成打击 / 防御时 `NGame.Instance.ScreenShakeTrauma`（不判空）+ `Task.Delay(300)` | 事件转写置空（`EventUiStub`）：把这些事件类型（含状态机、闭包）里对界面层方法（`MegaCrit.Sts2.Core.Nodes*` 与 Godot 引用类型）的调用改成「弹出参数、压入返回类型的缺省值」，`Task.Delay` 改成已完成的任务 |
| TRIAL | `NEventRoom.Instance.Layout`、`SetPortrait`、`AddVfxAnchoredToPortrait`（实例化场景） | 同上；另外 `REJECT → DOUBLE_DOWN`（正式游戏是弹「放弃本局」确认框）不出现在合法动作里（不支持） |
| WATERFALL_OF_OBVIOUS_SECRETS | `NEventRoom.Instance.SetPortrait` | 同上 |
| PUNCH_OFF | `Nab` 里 `NGame.Instance.ScreenShakeTrauma`；`PunchEachOther` 里取生物节点做动画 | 同上 |

置空的调用清单在启动日志 `[boot] 事件界面置空：…` 里逐条列出（本轮实测 29 处，都是表现）。2026-12-01（分支 `python/macro-beam`）按 `docs/host/event-sweep.md` 第 3.1 / 3.2 节补了 DENSE_VEGETATION、JUNGLE_MAZE_ADVENTURE 两个事件类型，并把 `MegaCrit.Sts2.Core.Audio` 命名空间（`NDebugAudioManager` 等）算作界面层。另外加了一道兜底：**任何一步执行期间游戏日志出现 `[ERROR]`（多半是任务抛异常被吞、效果被截断），这一局立即标为中止**（`run_aborted`），不让它带着被截断的状态继续。本轮小样 24 局里没有触发。

FakeMerchant（假商人）：原来是界面里的商店，现在是 `fake_merchant` 界面（买、离开）；扔污秽药水开战不支持。（2026-12-01 修：之前这个界面因为事件开场就被标成 `IsFinished` 而从不出现，见第 8.1 节。）

### 4.5 商店「残留货架」警告

读码查清：`FakeMerchant.BeforeEventStarted` 用 `MerchantSynchronizer.SetMerchantInventory` 把假商人的货架放进同步器，而清空只在 `MerchantRoom.Exit`（`OnMerchantExited`）里做，事件房离开时不清。所以遇到过假商人之后再进真商店，`OnMerchantEntered` 就会打 `Entered a merchant while a merchant was already active!`。正式游戏同样如此（不是外壳问题）；进店时货架按玩家槽位覆盖，不影响内容。冒烟里出现警告的铁甲战士批确有 FAKE_MERCHANT（`SMOKE-IRONCLAD-01` 轨迹里有）。

## 5. 测试模式的四处实质分支

1. **三选一卡包**（`CardSelectCmd.FromChooseABundleScreen`）：执行期间关测试模式走正式分支，`NChooseABundleSelectionScreen` 由假界面接管，变成 `choose_bundle` 决策点。
2. **开局选幕与首领替换**：`ActModel.GetRandomList` 与 `RunManager.ShouldApplyTutorialModifications` 执行期间关测试模式。全解锁的含义是「全部幕已发现」，所以启动时把全部幕标为已发现（`ProgressState.MarkActAsSeen`）；首领替换按 `UnlockState.all` 全部见过，不改任何东西（读码）。**没有单独核对「正式分支与测试分支在全解锁下选出的幕与首领相同」**（推断相同）。
3. **玩家死亡补回结束回调**：死亡时照正式游戏补调一次 `RunManager.OnEnded(false)`（`ShouldSave` 为假：只做内存里的事，写盘段全部跳过；写盘入口另有兜底拦截）。实测小样 24 局全部走到死亡，写盘拦截 0 次、存档比对无差异。
4. **卡牌「滚石」（`RollingBoulderPower.AfterPlayerTurnStart`）——只调查，不改**（读码）：
   - 测试模式：对 `HittableEnemies` **一次** `CreatureCmd.Damage(多目标)`。多目标伤害分两段：先按列表次序对每个目标做「改伤 → `BeforeDamageReceived` → 扣血」，**全部目标扣完血之后**再逐个做 `AfterBlockBroken` / `AfterCurrentHpChanged` / `AfterDamageGiven` / `AfterDamageReceived`，最后一次性 `Kill` 所有被打死的。
   - 正式游戏：`NRollingBoulderVfx` 每帧推进巨石，巨石左缘越过某个敌人视觉框左缘时发 `HitCreature`，回调里对**这一个**敌人调一次 `DoDamage`；全部命中后 `Task.WhenAll`。命中次序按屏幕 X 位置（推断与 `HittableEnemies` 的槽位次序相同，未核）。每次单目标调用在自己的那一帧里同步跑完到第一个真实等待（`Cmd.CustomScaledWait`，在 `Kill` 之后），所以效果上是**一个敌人的伤害、受伤钩子、死亡结算全部做完，再打下一个**。
   - 结果上可能的差别：① 前一个敌人的受伤 / 死亡钩子（反伤、死后召唤、同伴死亡加力量、Osty 等）在后一个敌人改伤之前生效，会改变后一个敌人受到的伤害；② 死亡次序与打死敌人时的连锁（战斗是否在打到后面的敌人之前已经判胜）；③ 若钩子消耗随机数（如 CombatTargets 流），次序不同会让流计数与结果不同；④ 命中次序若与槽位次序不同，以上都会变。只打一个敌人时两者相同。
   - 宿主改成正式行为（按次序逐个单目标 `DoDamage`）后，Rust 内核（一直对着测试模式校验）在多敌人、有受伤 / 死亡钩子的局面会对不上的风险是实打实的。**本轮没有做最小场景实测**（电池供电，时间优先给自检），宿主保持测试模式行为。复现材料要用「滚石 + 2 个以上有受伤钩子或死亡钩子的敌人」的根，建议另开任务用对拍器的场景构造做 A/B。

## 6. 快照与 `peek`

**合法时点**：地图界面。外壳在当前房间处理完、站到地图边界时，立刻按官方路径离开房间：`LoadIntoLatestMapCoord(new MapRoom())`（走 `EnterMapPointInternal`：`ExitCurrentRooms` 做未领奖励的 `OnSkipped` 与各房间 `Exit` 的副作用，然后站进一个不建新房的 MapRoom）。快照恢复走的是完全相同的调用，所以「存取」与「不存取」之后的局面逐字一致，地图界面始终是「离开房间之后」（约定第 3.3 节的坑）。其它界面取快照报 `illegal_snapshot_point`。与正式游戏的差别：离开房间提前到「处理完当前房间时」，中间只隔地图投票；正式流程离开前先把 `ActFloor` 设成下一格行号，这里离开时还是当前格（推断无影响，没核每个 `Exit` 钩子）；每次多进一个 MapRoom，`NextRoomId` 多加 1（只用于联机位置）。

**做法**：官方存档（`ToSave`）+ 三处补丁（`CanBeModified` 为假的点、四个同步编号、进度状态）+ **地图生成次数**（本轮 `peek` 自检查出：读档后地图生成次数从 1 数起，第二幕以后与不经存取的局面不同；摸底的指纹含它，但恢复时没设回。只用于联机投票的新旧判断，已在恢复时设回）。`snapshot export:true` 把这些序列化成 `data`（`formatVersion`、`save`、编号、`cantModify`、`progress`，约 50 KB），另一个外壳进程 `restore data:…` 就能恢复出同一局（不需要先 reset）。

**恢复时收尾挂起的决策点**（2026-12-01 修，分支 `python/macro-beam`）：恢复快照前，把还挂着的选牌 / 卡牌奖励 / 卡包 / 奖励组以「不选」收尾（让等着它们的旧任务在旧局面上走完），而不是只把引用置空。原来的做法下，`peek nodes` 进战斗房时开战回合开始的遗物（`TOASTY_MITTENS` 回合开始从手牌选一张消耗）挂起的选牌会让旧任务一直挂着，之后同一进程里恢复别的快照、走进战斗房时房间不开战、直接被当成走完（界面回到地图）。束搜索试跑在第二幕全部战斗房上撞到（`docs/plan/macro-beam-v0-results.md` 第 3 节）。回归自检 `python3 -m laplace.checks.stale_decision`；`stats` 的 `abandonedDecisions` 记收尾次数。`reset`（`CleanUpRun`）开头同样先收尾，不让挂起的旧任务（含战斗回合循环）跨局泄漏。与 `docs/host/event-sweep.md` 第 3.3 节（`peek` 进「开战弹选牌」的战斗后不再打战斗、跨 reset 泄漏，CHOICES_PARADOX）是同一机理：用该文档的 `event_sweep.py --scenarios-only` 指向本分支构建复验，「peek nodes + CHOICES_PARADOX」为 ok（之后照常开战并打完）。

### 6.1 进了战斗房却没开战、旧回合循环没结束：明确中止（2026-12-02）

- **进了战斗房却没开战**（类别 `combat_not_started`）：当前房间是没有预先结束的 `CombatRoom`，却既不在战斗中、也没开过战（外壳订阅 `CombatManager.CombatBegan` / `CombatEnded` 记下开过战的战斗状态），也没有挂起的决策点、整局也没结束。每个动作之后（`AfterAction`）检查；泵在这种局面最多多等 2 s（正常开战在同一次泵里就到了，不等满上一场回合循环的 10 s 超时）。原来这种局面被界面判断当成 `map`，房间被当成处理完离开、没有任何报错（`event-sweep.md` 第 3.3 节的「试走后不再打战斗」就是这样悄悄污染结果的）。
- **旧回合循环没结束**（类别 `stale_turn_loop`）：恢复快照（含 `peek` 内部的恢复）与 `reset` 拆掉旧局面之后，检查 `CombatManager` 记的回合循环任务已结束（最多再泵 1 s 让被取消的循环退出），没结束就中止。
- 两类都是整局级的「致命」中止：`restore` 不解除（恢复照常做完，响应 `screen: aborted`），直到下一次 `reset`（`reset` 会重新检查回合循环；回合循环是进程级的，没结束时新局开局即中止，换进程才能恢复）。`peek` 试走里撞到时，先恢复回 `peek` 之前，再返回错误 `run_aborted` 并中止这一局。
- 回归自检 `python3 -m laplace.checks.combat_not_started --out DIR`：用调试命令 `debug_stall_turn_loop`（把回合循环任务换成永不完成的任务，模拟老问题的机理）造出局面，一个进程一个场景——对照（不模拟，走进战斗格应开战）、走进战斗格（`combat_not_started`）、恢复快照（`stale_turn_loop`，之后 `step` 报 `run_aborted`）、`peek nodes`（`run_aborted`，这一局中止）、同进程 `reset`（`stale_turn_loop`）。实测 5/5 通过。

**进房快照**：每次投票进新格时，在官方自动存档点（`SaveManager.SaveRun(null)`，旧房已退、新房未建、未掷房型）取一份；恢复后 `LoadIntoLatestMapCoord(null)` 重进那一格。外壳同时记本房间里做过的动作，`peek` 在房间里时「恢复进房快照 + 重放房内动作」回到当前状态。本房间里打过战斗时不支持（重放要重新求解）。

**`peek` 查询**（一次请求可以多个，在同一次保存 / 试走 / 恢复里取完；结束时外壳自己核对整份存档与 peek 前逐字相同，不同就中止这一局）：

| kind | 在哪 | 返回 |
|---|---|---|
| `nodes`（`coords`? 缺省全部可走点，`combat_rewards` 缺省 true） | 地图 | 每格进房后的房型、遭遇、事件与选项、商店货架、宝箱遗物、休息处选项；进房就停在决策点（如开战弹选牌）时另带 `pending` / `pendingLegal`（2026-12-02 补，写法同上）；战斗房再用「杀光敌人 + 判胜」结束，读战后奖励组 |
| `path`（`coords`） | 地图 | 沿路线逐格进房（内容强制跳过），每格房型等；问号房房型准确，其余只对第一格准确 |
| `event_options` | 事件 | 每个可选项试选后的生命 / 金币 / 牌组 / 遗物 / 药水与界面；停在决策点（选牌、卡牌奖励、奖励组、卡包、Crystal Sphere）时另带 `pendingLegal`（合法动作键）与 **`pending`**（2026-12-02 补：该界面的内容，与观测 `screen` 同一写法；选牌即来源 `context.kind` / `context.source` / `context.prompt`、候选牌 `options`、`min` / `max`、`inCombat`） |
| `rest_options` | 休息处 | 与 `event_options` 同一写法（每个休息处选项选完之后），2026-12-04 补 |
| `select_outcomes` | 房间里的选牌界面 | 每个候选「只选它（加入式选牌再确认）」之后的变化：`cands[i]` = `{action, screen, outcome}`；`context` = 选牌来源，`multi` = 这个界面可选多张（单张结果不代表多张一起选），2026-12-04 补 |
| `combat_rewards` | 待解战斗 | 杀光敌人后的奖励组 |

2026-12-04 补（分支 `python/policy-inputs4`）：`event_options` / `rest_options` 的每个选项另带 **`outcome`**：选完之后相对选之前的变化，`dhp` / `dmhp` / `dgold`、`hp` / `mhp`、`cardsAdded` / `cardsRemoved`（牌条目与观测同一写法，按 ID + 升级 + 附魔与层数 + 苦难的多重集求差，所以「变化」「升级」「附魔」都表现为失去旧牌、得到新牌）、`relicsAdded` / `relicsRemoved`、`potionsAdded` / `potionsRemoved`（ID）。查询给 **`expand: true`** 时，选项停在房间里的选牌界面的，对每个候选再试走一层（选项 → 选这张），结果放在该选项的 `select` = `{context, multi, cands}`（`cands` 同 `select_outcomes`，`outcome` 是相对「选项之后」的变化）。开销是候选数倍的恢复 + 重放。

强制结束战斗读奖励的已知差别：逃跑的敌人（金币比例）、偷钱 / 偷牌的敌人、看战斗过程的遗物会让它与实打不同。

## 7. 日志

`reset` 给了 `log_dir` 才写；每局两份，复现材料在 `<log_dir>/repro/<战斗编号>-seg<段>-<类>/`（`root.json`、`route.json`、`info.json`、`rust-last.json`）。

调试开关（2026-12-02 补）：外壳进程的环境变量 `LAPLACE_DUMP_PENDING_SOLVE=<目录>` 给了时，每次调内核求解之前把根与策略覆盖写到 `<目录>/pending-solve/`（`root.json`、`policy.json`、`info.json`）。求解里外壳死掉或卡住时，留下的就是那一次的根，可直接交给 `sts2 solve`（见 [`shell-silent-exit.md`](shell-silent-exit.md)）。

**战斗日志** `<run_id>.combat.jsonl`，每场一条：`combat_id`、`run_id`、`macro_step`（局外步序号）、`seed`、`character`、`ascension`、`game_mode`、`act`、`floor`、`act_floor`、`room_type`、`encounter`、`encounter_class`（weak / normal / elite / boss）、`parent_room`（事件战）、`next_room_types`（下一层可达房型）、`start`（完整牌组 / 遗物 / 药水 / 生命 / 最大生命 / 金币；牌与遗物条目与观测同一写法，见下）、**`dominion` / `act_dominion`**（2026-12-01 补，见下）、`preset`、`policy`（实际用的整份策略）、`pricing`、`solver_claim` / `solver_hp_lost` / `solver_nodes` / `solver_termination` / `solver_ms`、`segments`（每段：根指纹、求解状态、节点、路线步数、回放状态、执行步数、重解标记）、`live_outcome` / `live_won` / `kernel_outcome`、`kernel_terminal`、`terminal_summary_ok`、`terminal_diffs`、`mismatch`（类）、**`at_combat_end`（真游戏 `Hook.AfterCombatEnd` 那一刻的生命 / 最大生命 / 金币）**与 **`afterPostCombat`（原版走完战后段、奖励已生成之后的实际数值）**、`start_potion_slots` / `end_potion_slots` / `potions_used`（逐开战槽位是否被用掉）、`divergence`、`resolves`、`lost_continuations`、`abort`、`t`（抓根 / 求解 / 回放 / 真游戏执行 / 内核取步 / 战后泵 / 合计）。

**2026-12-01 补的日志字段**（分支 `python/macro-beam`）：

- 顶层 `dominion`：开战时当前生效的领域（同 `observation.run.dominion`，首领战里为空、标准模式为 null）；`act_dominion`：本幕的领域（同 `observation.omniscient.acts[i].dominion`，首领战里也有）。
- `start.relics`：原来是 ID 字符串数组，改成与观测 `player.relics` 同一种对象 `{id, stack, counter, counters}`。`counters` 是官方存档里这件遗物的全部整数存档字段（名字 → 值，如 `PEN_NIB` 的 `AttacksPlayed`），没有为 null；`counter` 是只有一个整数存档字段时它的值，否则 null。布尔、ID、牌这类存档字段不进（仍在 `player.saved` 里）。读旧日志时字符串条目按 `{id, stack:1, counter:null}` 处理。
- `start.deck[i].growth`（观测里的牌条目同样有）：牌的永久成长值，取官方存档里这张牌名为 `Increased*` 的整数存档字段之和（v0.114.0 只有 `GENETIC_ALGORITHM` 的 `IncreasedBlock`、`THE_SCYTHE` 的 `IncreasedDamage`、`SHOW_OFF` 的 `IncreasedAim`）；没有为 null。计数类存档字段（`DOWSING.RoomsEntered`、`GUILTY.CombatsSeen` 等）不算成长，不进这个字段。
- `select_mode` 与 `segments[i].choiceWindows`（2026-12-02 补，第 7.2 节）。
- `policy_sha`：这一场实际用的整份策略的指纹（`cached_route` 的校验用）；`route` / `cached_route` / `cached_route_segments`：见第 7.1 节。

### 7.2 回放时选择的交法 `select_mode`（2026-12-02）

- `pause`（缺省）：回放路线时，路线里的选择交给真游戏的方式改成「本地选牌器」：暂时摘掉外壳的静态测试选牌器、用 `CardSelectorStack.UseLocalSelector` 装上路线选牌器。选牌命令（`CardSelectCmd.FromHand` 等）因此走正式游戏界面选择的分支：先 `ReserveChoiceId` + `SignalPlayerChoiceBegun`（暂停），最后在 `ShouldSelectLocalCard` 分支里由本地选牌器给出选择。回合开始的选择（`AfterPlayerTurnStart` 里的 TyrannyPower、EntropyPower 等）因此排在同回合 `AfterSideTurnStart`（FurnacePower、Crossbow 等）之后，与正式游戏、内核同一次序（`docs/fidelity/fork-fixes-round9.md` 第 3 节、`fork-fixes-round8.md` 第 4 节）。
- `push`：旧做法（`PushSelector` 压路线选牌器，选牌器同步返回、不发暂停信号），留作 A/B 与复现旧数据。缺省值可用环境变量 `LAPLACE_SHELL_SELECT_MODE=push` 改。
- 战斗日志加 `select_mode`；每段加 `choiceWindows`（这一段回放中真游戏向路线选牌器要选择的次数）。
- 正式游戏的暂停分支还会预留选择编号、生成 hook 动作，所以 `pause` 下一场有选择的战斗之后，快照里的同步编号（`choiceIds`、`nextHookId`）与 `push` 不同（同一构建、同一模式内照常可复现）。
- 实测见第 15 节。

### 7.1 `return_route` 与 `cached_route`（2026-12-01 补）

- `return_route: true`：战斗日志带回可回放的路线 `route = {policySha, segments:[{rootSha, claim, claimHpLost, actions}]}`。每段一条（开战一段；发散重解、败局接续各加一段），`rootSha` 与 `segments[i].rootSha` 相同（抓到的根 JSON 的 SHA-256 前 16 位），`actions` 是求解器给的原样动作序列。一场普通战约 1 KB。
- `cached_route: <上一次的 route>`：每段抓根后，在缓存路线里找 `rootSha` 相同的段，找到就**跳过搜索**，直接走 `route_trace` → 真游戏回放 → 终局比较（与正常求解完全同一条路径；该段记 `cachedRoute: true`、`nodes: 0`、`termination: "cached_route"`）；找不到的段照常求解。防误用：缓存路线的 `policySha` 与这一场的策略指纹不同就整份不用；开战段的根不在缓存里就不用。顶层 `cached_route` 记 `"used"` / `"rejected:policy …"` / `"rejected:root …"`，`cached_route_segments` 记用了几段。
- 保证（实测，`docs/plan/macro-beam-v0-results.md` 第 1 节）：同根命中时结局、`at_combat_end`、`afterPostCombat`、终局摘要、自称、药水使用与正常求解逐项相同；传别的战斗的路线被拒绝、结果与不传相同。依据：求解在并行度 1、不限时下对同一个根是确定的，所以缓存只省时间、不改结果。
- 局限：根指纹只覆盖抓到的战斗状态（加幕号与地图坐标）。若真游戏里有根不包含、却影响回放的状态，回放会按发散处理（照常重解剩余部分），不会把错误的路线硬放进去。

**局外轨迹** `<run_id>.macro.jsonl`：首条 `start`（含 reset 请求原文）；每步一条 `step`：`step`、`screen`、`act`、`floor`、`observation`（动作之前的）、`legal_actions`、`action`、`extra`（调用方原样，如策略名、对数概率）、`peek_used` / `peek`（这一步之前调过的 peek 及结果）、`combat_log_id`、`ms`；恢复快照记一条 `restore`；尾记 `end`：胜负、中止与原因、死亡的幕 / 层 / 遭遇 / 事件、终局生命（通关时见下）、战斗数、是否有重解、对不上场次、游戏模式、策略标签（从 `extra.policy` 收集）、定价标签（reset 的 `pricing_tag`）。

**通关时的生命**（2026-12-02 起）：`RunManager.WinRun` 先 `OnEnded(true)`、再 `GuaranteeKillAllPlayers`（剧情上把玩家全部杀死），所以通关后活的生命恒为 0（原来尾记 `final_hp`、`end.hp` 与观测 `player.hp` 都是 0）。外壳在 `GuaranteeKillAllPlayers` 入口记下这一刻之前的生命 / 最大生命：通关局的 `end.hp` / `end.maxHp`、尾记 `final_hp` / `final_max_hp`、观测 `player.hp` / `player.maxHp` 都改成这个值，原值另记 `end.hpAfterWinRun`、`player.hpAfterWinRun`（= 0），`end.hpSource` = `before_win_run_kill`。官方存档（观测 `save`）里仍是 0。实测（`IRONCLAD:PLT1000001` GreedyElite 通关）：`final_hp` 19，与最后一场 TEST_SUBJECT_BOSS 的 `afterPostCombat.hp` 19 相同。

**胜利终局池**（2026-12-01 补）：`solve_combat` 带 `victory_pool: true` 时，求解请求加 `returnVictoryPool`（与 `victory_pool_limit` → `victoryPoolLimit`，见 `reference/ffi-resident-handle.md`「胜利终局池」），战斗日志多一个 `victory_pool`（第 0 段的池；每段另记在 `segments[i].victoryPool`）：池的计数 `victoriesSeen` / `collected` / `replayedWon` / `nonDominated` / `limit` / `note`?，与 `entries`：每条的资源向量（`finalHp`、`potionSlotsUsed`、`maxHpDelta`、`goldDelta`、`growthDelta`、`runRngCounters`）、目标值 `objectiveCenti`、动作步数 `actionCount`——**去掉了动作序列**以控制体积。缺省关；打开与否不改变求解的主结果（句柄侧的保证）。实测（`IRONCLAD:VP1` 一局 26 场）：每场的池约 0.1~1.3 KB，整局战斗日志约 170 KB；败局（没见过胜利终局）时 `entries` 为空。并行度大于 1 时句柄只收集调用线程的部分（`note` 写明）。

**求解器自称数值对不上**（2026-12-01 起）：常驻句柄返回 `InternalError` / `route_replay_mismatch`（路线与终局状态照常给出，只是搜索自称的掉血等与内核重走不一致）时不再中止，照常回放这条路线、由真游戏裁决；该段记 `solverError`（`status`、`errorCode`、`error`、`finalStateCheck`），战斗日志 `solver_errors`（`["s<段>:route_replay_mismatch"]`），复现材料 `repro/<场>-seg<段>-solve-claim-mismatch/`，尾记 `combats_with_solver_error`。其余求解失败（没有路线、`route_replay_failed`、`Unsupported` 等）仍中止这一局。

**事件战在某一步里结束**（2026-12-01 起）：真游戏在执行某一步时结束了战斗（事件战胜利后立刻恢复父事件，动作之后找不到本地玩家而抛异常），这一步算已执行、内核用这一步的响应比结局，段记录 `goneDuringStep`；训练假人超时逃走（`RanOutOfTime`）时真游戏一侧按负算、段记录 `ranOutOfTime`。

## 8. 自检（都能单独跑，都在 `python/` 下 `python3 -m laplace.checks.…`）

| 自检 | 结果（实测） |
|---|---|
| 协议健壮性 `protocol_robustness` | 26 项全部返回预期的结构化错误码（坏 JSON、非对象、缺字段、不认识的命令、reset 前操作、没有的角色、恐惧模式非 10 级、不支持的模式、非法动作、在事件 / 战斗界面取快照、没有的槽位、预留命令、非战斗界面 solve_combat、坏 peek、坏快照数据…），进程始终存活 |
| 快照一致性 `snapshot_consistency --boundaries 20` | 6 角色共 **20 个房间边界**：「快照 → 走原路 A（12 步）→ 恢复 → 走分支 B → 恢复 → 照 A 的动作走 A'」每一步之后整份存档指纹 **20/20 逐字相同**；恢复后与快照时逐字相同 20/20；**跨进程**（进程 1 导出 → 进程 2 载入 → 照 A 走）**20/20 逐字相同**。A 里含战斗（同进程同句柄求解可复现）。有几个边界只有一格可走，分支 B 与 A 相同（`branch_diverged: false`） |
| 进了战斗房却没开战 `combat_not_started` | 5 个场景（第 6.1 节）全部按预期中止 / 不误报（2026-12-02） |
| peek 一致性 `peek_consistency --max-peeks 60` | 60 次 peek：地图 `nodes` 44 次，实走进房的房型 / 遭遇 / 事件 / 货架 / 宝箱遗物 **44/44 相同**；战斗奖励比较 20 场 **20/20 相同**（另 2 场实打时死亡、没有奖励可比）；事件 `event_options` 16 次，实选后的生命 / 金币 / 牌组 / 遗物 / 药水与界面 **16/16 相同**；60 次 peek 之后整份存档 **60/60 与 peek 前逐字相同**（修了地图生成次数之后） |

每次运行前后都做了存档目录、mods 目录、模组用户目录比对：**全部无差异**（第 12 节）。

`tools/laplace-host-fixes` 分支改完后各重跑一次（2026-12-01 晚）：协议健壮性 26/26；快照一致性 20 个边界进程内与跨进程都 20/20 逐字相同；`peek` 一致性（缺省 40 次）地图 30/30、战斗奖励 15/15（1 场实打死亡跳过）、事件 10/10、peek 后存档 40/40 逐字相同；存档比对均无差异。

`python/macro-beam` 分支加了 `return_route` / `cached_route`、战斗日志的领域字段与遗物 / 牌条目之后各重跑一次（2026-12-01 夜，同机另有两个任务）：协议健壮性 26/26；快照一致性 20 个边界进程内与跨进程都 20/20 逐字相同；`peek` 一致性 40 次：地图 30/30、战斗奖励 15/15（1 场实打死亡跳过）、事件 10/10、peek 后存档 40/40 逐字相同；存档比对均无差异。

### 8.1 调试命令与「小样没走到的路径」自检（2026-12-01 补）

**调试命令只用于测试，不在正常流程里使用**（`tools/laplace-host/ShellDebug.cs`）。只能在地图界面（当前房间已离开、至少走过一格）用，否则 `wrong_screen`；用过之后这一局尾记 `debug_used: true`，局外轨迹每次记一条 `kind: "debug"`（请求与结果原样）。

| 命令 | 参数 | 做什么 |
|---|---|---|
| `debug_enter_event` | `event`（事件 ID） | `RunManager.EnterRoomDebug(Event, Unknown, 事件)`：离开当前房间、进指定事件 |
| `debug_enter_room` | `room_type`（Monster / Elite / Boss / Shop / Treasure / RestSite）、`encounter`?、`shuffle_advance`? | 同上，进指定房型（战斗房可指定遭遇，可以是别的幕的遭遇，敌人数值按遭遇本身）；`shuffle_advance` = N 时进房前把洗牌随机数 `RunRngSet.Shuffle` 多推进 N 步（同一局面换一种抽牌顺序，首领探针量噪声用） |
| `debug_grant_relic` | `relic` | `RelicCmd.Obtain`（会走遗物的 `AfterObtained`，可能弹出选牌 / 卡包等决策点） |
| `debug_grant_card` | `card`、`upgrades`?（缺省 0） | `RunState.CreateCard` + `CardPileCmd.Add(…, PileType.Deck)`（与事件 / 遗物往牌组加牌同一条路，`AfterCardChangedPiles` 等钩子照常），要升级时再 `CardCmd.Upgrade`（锻造同一条路）；返回 `card`、实际 `upgrades`、`deckSize`（2026-12-02 补，首领探针用） |
| `debug_grant_gold` | `amount` | `PlayerCmd.GainGold` |
| `debug_win_combat` | — | **只在战斗界面可用**（其它调试命令只在地图界面）：复用 peek 的「杀光敌人 + `CheckWinCondition`」结束当前战斗，停在战后奖励界面，不恢复快照（第三幕侦察沿路线推进用）。血量、药水不变；逃跑 / 偷钱的敌人、看战斗过程的遗物会让奖励与实打不同（2026-12-02 补） |
| `debug_stall_turn_loop` | — | 把 `CombatManager` 记的回合循环任务换成永不完成的任务（模拟「上一场回合循环没结束」），只给 `combat_not_started` 自检用（第 6.1 节） |
| `debug_offer_rewards` | `rewards`：数组，每项 `{"kind":"card","count"?}`、`{"kind":"gold","amount"}`、`{"kind":"potion","id"?}`、`{"kind":"relic","id"?}`、`{"kind":"linked","of":[…]}` | `RewardsCmd.OfferCustom`（与事件 / 遗物发奖励同一条路；`ModifyRewards` 等钩子照常） |

读码确认这几条新走到的路径不写盘、不联网：`EnterRoomDebug` 与正常进房同样的离房 / 建房 / 进房，不调 `SaveRun`，`CombatReplayWriter.RecordInitialState` 只记内存；`RelicCmd.Obtain` 的 `MarkRelicAsSeen` 只改内存进度；`OfferCustom` 是正常发奖励的路径。第一次运行后存档比对无差异；写盘拦截 2 次，都是开头那场正常战斗胜利后 `CombatManager` 调的 `SaveProgressFile`（原有入口，被拦下；每场胜利一次，正常跑局里一直如此）。

**自检** `python3 -m laplace.checks.debug_paths --out DIR [--run IRONCLAD:DBG1] [--only 子串]`：先照常走完第一个房间，然后每个场景「地图上快照 S0 与指纹 F0 → 发调试命令、按脚本走回地图（每步记界面与全部合法动作键）→ 指纹 F1、快照 S1 → 恢复 S0（= F0）→ 重发同样的命令、照记下的键重走（= F1，且每步合法动作列表相同）→ 恢复 S1（= F1）→ 地图上能再取快照」，并按场景检查枚举。实测 **7/7 通过**，0 行 [ERROR]、没有中止：

| 场景 | 怎么造 | 走过的界面与动作 | 枚举检查 |
|---|---|---|---|
| AMALGAMATOR | `debug_enter_event AMALGAMATOR` | `event:0:…COMBINE_STRIKES` → `card_select:add` ×2 → `confirm`；牌组多了 ULTIMATE_STRIKE | 选够 2 张之前没有 `confirm`、选够之后没有 `add` |
| 假商人 | `debug_grant_gold 400` + `debug_enter_event FAKE_MERCHANT` | `fake_merchant:buy:0:FAKE_MANGO` → `fake_merchant:leave` | 有 `buy` 与 `leave`；**修了一处外壳错误**：假商人没有事件选项，`SetEventState` 开场就把它标成 `IsFinished`，原来的界面判断因此把它直接当成「事件结束」、从不出现 `fake_merchant` 界面（正式外壳的跑局里假商人一直被跳过）；改为只看是否已离开 |
| 三选一卡包 | `debug_grant_relic SCROLL_BOXES` | `choose_bundle` → `bundle:pick:0` | 至少两个卡包可选 |
| 关联奖励组 | `debug_offer_rewards`（关联组 [金币, 遗物] + 金币） | `reward:take:1.0:gold`（关联组子项）→ `reward:take:0:gold` → `reward:proceed` | 子项键 `<组>.<子>`；领一项后其余子项消失 |
| 卡牌奖励重抽 | `debug_grant_relic DRIFTWOOD` + `debug_offer_rewards [card]` | `reward:take:0:card` → `card_reward:alt:REROLL` → 新的三张 → `card_reward:pick:0` | 第一次有 `REROLL`（与 `Skip` 并列），重抽后 `REROLL` 消失、三张牌不同 |
| 逐张多选（删 2） | `debug_grant_relic EMPTY_CAGE` | `card_select:add` ×2 → `confirm` | 同 AMALGAMATOR |
| 逐张多选（变 3） | `debug_grant_relic ASTROLABE` | `card_select:add` ×3 → `confirm` | 同上（要 3 张） |

说明与限制：
- **关联奖励组在 v0.114.0 的游戏内容里没有任何地方构造**（读码：只有界面节点与类本身引用 `LinkedRewardSet`），正常跑局走不到，只能用调试命令造。领其中一项后外壳对关联组调 `OnSkipped`；组里只剩已关的关联组时同步器不认为「已领完」，外壳不自动关闭界面、要 `reward:proceed`（正式界面此时是否自动关闭没有核对）。
- 这些都是离线宿主里的检查，正式游戏里的对应界面没有对照。
- 本轮调试命令只覆盖上面这些界面；`debug_enter_room` 实现了但自检没用到。

## 9. 静态目录

`catalog --out <路径>`（或协议命令 `catalog`）：从 `ModelDb` 只读导出（`formatVersion` 2）。实测条目数：卡牌 718、遗物 316、药水 69、遭遇 85、事件 62（含测试 / 废弃条目，未过滤）。字段：卡牌 ID / 类型 / 稀有度 / 能量费（X 费为 `"X"`）/ 星费 / 卡池 / 关键字 / 可升级次数 / **基础数值 `vars`** / **逐级升级后的 `upgrades`**（费用、星费、关键字、完整变量、相对上一级变了的变量名）；遗物 ID / 稀有度 / 卡池 / `vars`；药水 ID / 稀有度 / `vars`；遭遇 ID / 房型 / 是否弱遭遇；事件 ID / 类名。`counts` 另记有变量的条目数与升级出错数。字段说明与样例：`docs/reference/examples/laplace-catalog-sample.json`（全量产物不入库）。

**数值在哪里（读码 + 实测，2026-12-01 补）**：卡牌、遗物、药水的数值都是动态变量（各模型的 `CanonicalVars` 建出的 `DynamicVarSet`），本地化模板只引用变量名，不含数值。第一版读出来全空，是因为 `DynamicVarSet` 枚举出来是「名字 → 变量」的键值对，按变量对象反射取 `Name` / `BaseValue` 取到的是键值对。现在直接读 `BaseValue`（变量类型一并导出：`DamageVar`、`BlockVar`、`PowerVar:VulnerablePower`、`CalculatedDamageVar` 等）。升级后的值要实例化：对规范模型 `ToMutable()` 拷一份，逐级 `UpgradeInternal(silent)` + `FinalizeUpgradeInternal()`（与读档恢复升级同一做法，不走钩子、不碰局面），再读变量、费用（`CardEnergyCost._base`）、星费、关键字；677 张可升级的牌 0 张出错；`maxUpgrades` 大于 5 的（只有 DINGY_DAGGER）只导到 5 级。

**读不到 / 不完整的**：
- 计算类变量（`CalculatedDamage`、`CalculatedBlock`、`CalculationBase`、`CalculationExtra` 等）的「基础值」只是公式的底数或系数，实际值要在战斗里按局面算（如 BODY_SLAM 的伤害 = 当前格挡）。
- 97 张牌没有任何变量（多是能力牌与效果写在代码里的技能牌）；其中 23 张升级只改代码分支（`IsUpgraded` 判断，如 ARMAMENTS 升级后改为升级全部手牌），费用、变量、关键字都不变——名单在样例文件 `upgradeOnlyInCodeBranches`。
- 83 件遗物、19 瓶药水没有变量：数值写死在代码里（如 PEN_NIB 的「第 10 次」）。名单在样例文件 `relicsWithoutVars` / `potionsWithoutVars`。这些只能逐个读码补表，本轮没做。
- 本地化文案读不到：文案表在游戏资源包（`res://localization`）里，离线宿主没有加载资源包，`LocString` 只返回键名。
- 角色归属只有卡池 ID。

## 10. 已知边界与不支持的内容

- 合法动作「尽量不少」做不到的：局外使用药水（只支持在奖励界面药水栏满时丢药水）、扔污秽药水给商人 / 假商人、Trial 的「放弃本局」、任何界面上的「放弃本局」。
- 关联奖励组（`LinkedRewardSet`）：v0.114.0 的游戏内容不会产生；用调试命令造过一次（第 8.1 节），领其中一项后其余关闭；只剩关联组时要手动 `reward:proceed`。
- 开局选幕 / 首领替换的正式分支与测试分支在全解锁下结果相同：推断，未核。
- 地图边界提前离开房间与正式游戏的时序差别（第 6 节）。
- `peek` 的强制结束战斗与实打的奖励差别（第 6 节）；房间里打过战斗后不能在房间里 peek。
- 知识恶魔领域（恐惧模式）的开局二选一现在会作为 `card_select` 暴露给调用方，但内核的 `resume_dominion_hook_choice` 从没被对拍过（恐惧审计第 172 行）；小样里没走到。
- 求解器自称败局时给的路线可能在战斗结束前就停了：外壳从当前状态接着解（`lost_continuations`），不算发散。
- `TurnSetup` 根（开战就停在内核选择上）`route_trace` 不认识，回放会停在第 1 步按发散处理（沿用第一块）。
- 静态目录：数值写死在代码里的 83 件遗物、19 瓶药水，只改代码分支的 23 张牌的升级，计算类变量的实际值，都读不到（第 9 节）。
- 代码归属只做了一部分（第 1 节）。

## 11. 验收小样（电池供电、可能低电量模式；并发 2 进程；耗时只当量级）

### 11.1 标准模式，进阶 10，6 角色 × 3 种子（18 局）

普通战 fast-normal、精英 prod、首领 prod-boss，并行度 1，简单策略，经协议。

- 崩溃 / 卡死：**0 / 0**；中止：0；整局 **18/18 走到死亡**（0 通关；死在第一幕 6 局、第二幕 8 局、第三幕 4 局；2 局死在事件 SLIPPERY_BRIDGE、BRAIN_LEECH——简单策略的事件规则不够保守，之后把阈值从 40% 改到 50%，没有重跑）。
- 战斗 250 场；**逐场终局摘要一致 246/250 = 98.4%**（约定线 99%，未达）；发散 / 重解 **0**；败局接续 1 场。
- 对不上的 4 场全部属于冒烟已知的类：偷牌返还口径（THIEVING_HOPPER_WEAK，3 场：`终局:deck`，冒烟第 1 类）、BATTLEWORN_DUMMY 事件战提前结束（1 场：真游戏已结束而内核未结束，冒烟第 5 类）。复现材料在 `target/laplace-host/acc-std/logs/repro/`。
- 单进程平均每局墙钟 **8.4 s**（每局求解合计占 94.3%，**非求解开销 5.7%**：回放约 0.11 s / 局、局外步约 0.14 s / 局、抓根约 0.014 s / 局；本批没有快照）。两进程并发总吞吐约 **810 局 / 小时**。
- 常驻集：每个进程随局数从约 200~315 MB 涨到 430~470 MB 后持平（各进程 9 局），没有跑 100 局以上的曲线。

### 11.2 恐惧模式，6 角色 × 1 种子

- 6 局都能开局，全部走到死亡（走到：第一幕 3 局、第二幕 1 局、第三幕 2 局；1 局死在事件 WHISPERING_HOLLOW）；崩溃 / 卡死 / 中止 0。观测里能看到当前领域（如第一幕 `SOUL_FYSH_DOMINION`）。
- 战斗 69 场，终局摘要一致 64/69；对不上 5 场全部是 PEN_NIB 计数没取模（冒烟第 2 类，同一局拿到笔尖之后的每一场）。发散 0。

### 11.3 恐惧模式，6 角色 × 2 种子（`tools/laplace-host-fixes` 分支，2026-12-01 晚；电池供电、并发 2 进程）

种子 `D1` / `D2`，简单策略，`auto` 档位，经协议（`runner --mode Dread`）。领域序列由种子决定，与角色无关：`D1` 是 灵魂鱼 → 知识恶魔 → 女王，`D2` 是 乐加维林女族长 → 凯撒蟹 → 永恒之镜。

- 12 局崩溃 / 卡死 / 中止 **0**，全部走到死亡（0 通关）。走到：第一幕 2 局（DEFECT D1 第 13 层精英、SILENT D2 第 17 层首领）、第二幕 9 局（第 27~33 层；死在精英 6 局、普通战 2 局、首领 1 局）、第三幕 1 局（IRONCLAD D2 第 37 层）。
- 战斗 158 场（普通 60、弱 58、精英 27、首领 13）：**逐场终局摘要一致 158/158**；发散 / 重解 0；求解器自称数值对不上 0。
- **知识恶魔领域的开战二选一**：`D1` 的 6 局里有 5 局走进第二幕，共 24 次开战选择，**全部作为 `card_select` 交给了调用方**（`screen.inCombat: true`，`context.kind` = `FromChooseACardScreen`，`canSkip` 为假，合法动作只有 `card_select:pick:0:SLOTH` / `card_select:pick:1:AMNESIA`、没有空选），选完后进入待解战斗。简单策略都选第一项（懒惰）；另用 `IRONCLAD:D1` 单独跑了一局全选「失忆」：6 次选择、17 场战斗终局一致 17/17。这里的选择发生在抓根之前，内核导入的是选完之后的状态，所以内核的 `resume_dominion_hook_choice` 路径**仍然没有被走到**（审计第 172 行那一条不变）。
- 存档比对：两批运行前后均无差异。

### 11.4 没跑的

120 局整批、同进程 100 局以上的内存曲线、空闲机器上的耗时、单进程（并行度 1 进程）吞吐。

## 12. 写盘入口与存档比对

沿用摸底与冒烟文档的清单（自动存档、进度存档、跑局历史、删当前存档、联网上传、Steam 统计、回放写出、Godot 文件接口、Sentry 等），外壳 `ShouldSave` 恒为假，并对 `SaveManager.UpdateProgressWithRunData / SaveRunHistory / DeleteCurrentRun / SaveProgressFile`、`RunHistoryUtilities.CreateRunHistoryEntry`、`MetricUtilities.Upload*`、`StatsManager.IncrementArchitectDamage` 兜底拦截（新增 `SaveProgressFile`）。正式外壳新走到的路径（正式的开局选幕与首领替换、三选一卡包正式分支、`OnEnded` 补调、进房快照钩子在 `SaveManager.SaveRun` 前取 `ToSave`）读码确认只读进度或只写内存；`SaveRun` 本身照常执行，写的是内存存档。

本轮所有运行（Python 驱动的试跑、三个自检、两批小样，`run.sh` 导出目录 1 次）运行前 `pgrep -x "Slay the Spire 2"` 都没有游戏进程；每批前后比对存档目录 5308 项、mods 目录 503 项、模组用户目录 75 项，**全部无差异**；写盘兜底拦截 0 次。

## 13. 发现的内核 / ffi 问题

没有新的类。小样里对不上的都属冒烟已知的 5 类中的 3 类（偷牌返还、PEN_NIB 取模、BATTLEWORN_DUMMY）。复现材料：`target/laplace-host/acc-std/logs/repro/`、`target/laplace-host/acc-dread/logs/repro/`（不入库）。

## 14. 没有验证的东西

- 正式游戏（全部是离线宿主；没有任何实机或联机验证）。
- 滚石的最小场景实测（第 5 节）。
- 按小样 24 局的轨迹统计（实测）：CRYSTAL_SPHERE 走过 2 次（6 次点格）、TRIAL 7 步、WATERFALL_OF_OBVIOUS_SECRETS 2 步、PUNCH_OFF 1 步，都没有触发 [ERROR] 中止；奖励界面丢药水 41 次、宝箱开 / 拿 43 次。**没有走到**：AMALGAMATOR、三选一卡包、假商人、关联奖励组、卡牌奖励重抽、多张选牌的逐张加入——这些只确认了编译、补丁安装与转写清单。（2026-12-01 起用调试命令各走过一次，见第 8.1 节；关联奖励组正常跑局里不会出现。）
- 120 局、100 局以上内存曲线、空闲机器耗时。
- 恐惧模式的规则差别（按约定不在本任务）。

## 15. 第二轮外壳修整（2026-12-02，分支 `fix/shell-round2`）

同机另有一整夜的验收批次（5~6 个外壳进程）和别的子代理在跑，下面的耗时只当量级；本轮同一时间只跑 1 个外壳进程。全部是离线宿主里的结果，没有实机或联机验证。

| 条 | 状态 | 做法与依据 |
|---|---|---|
| 进了战斗房却没开战 / 旧回合循环 | 已修 | 第 6.1 节；回归自检 `combat_not_started` 5/5（实测） |
| `PLT1000001` 地图界面没有合法动作 | 查清，`main` 上已不复现 | 不是换幕路径没处理，是试点用的旧构建（早于 d4272f7）里 `peek event_options` 试走进了带开战选牌（TOOLBOX）的事件战，之后所有战斗房被悄悄跳过，走到第二只首领格后没有可走点（`cloud-collect.md` 第 8.2 节）。现在的外壳在这种局面会按第 6.1 节中止 |
| 回合开始的选牌次序 | 已修 | 第 7.2 节 `select_mode: pause`（缺省） |
| `peek` 停在选牌界面带上选牌内容 | 已修 | 第 6 节表格 `pending`；选牌上下文新增 `source` |
| 通关时生命是 0 | 已修 | 第 7 节「通关时的生命」 |
| `unsupported_outer_unwind_frame` | 查了，外壳不能绕过 | 内核搜索里的情形，见 `cloud-collect.md` 第 8.2 节；不改 Rust |

**回合开始选牌次序的实测**（同机有重负载）：

- `REGENT:ACCEPT-15`（简单策略，与验收批次同设定）：`push` 下第 19 场 AXEBOTS_NORMAL 照旧「真游戏已结束而内核未结束」（真游戏执行 56 步就胜、内核没结束）；`pause` 下 59 步走完、内核 `CombatEnded`、终局摘要一致。整局其余部分两种模式相同（第 40 层死亡、21 场）。
- A/B 小批（6 角色 × 种子 `SR2-01` / `SR2-02`，加 `REGENT:SMOKE-REGENT-07`，共 13 局、各 257 场，其中 116 场回放中真游戏向路线要过选择）：`push` 1 场对不上（`SMOKE-REGENT-07` 第 11 场 `回放:live_map_fail`：君王之剑已被回合开始的选择消耗，同一类次序问题），`pause` **0 场**。除这一局第 11 场及其之后（分叉后路线不同）的 15 场外，其余 242 场两种模式的根指纹、真游戏结局、`at_combat_end` 逐场相同；13 局的胜负、死亡层数、战斗数相同。
- 没有逐个核对 Entropy + Crossbow 那一场（第八轮甲 4 的原始局是摸底冒烟用的旧外壳跑的，种子与路线在现在的外壳里复现不出同一场）。

**对已有数据可比性的影响**：

- `select_mode` 缺省从旧做法换成 `pause`：带回合开始选择、且同回合 `AfterSideTurnStart` 会看见或改变选择结果的战斗，真游戏一侧结果会变（向正式游戏靠拢）；而且有选择的战斗之后快照里的同步编号（`choiceIds`、`nextHookId`）与旧构建不同，所以**新旧构建的整份存档指纹不能直接比**（同一构建内照常逐字可复现）。需要对照旧数据时用 `LAPLACE_SHELL_SELECT_MODE=push`。
- 新增中止类别 `combat_not_started`、`stale_turn_loop`：以前这类局会「正常」走下去但不打战斗，现在中止。
- 通关局的尾记 `final_hp`、`end.hp`、观测 `player.hp` 从 0 变成真实值（多了 `hpAfterWinRun`、`hpSource`）。
- 战斗日志多 `select_mode`、`segments[i].choiceWindows`；`peek` 结果多 `pending`（`nodes` 里另有 `pendingLegal`）；选牌上下文多 `source`；响应多 `abort_category`。原有字段不变。

**自检（本分支最后构建，同机有重负载）**：`event_sweep` 全量 62 个事件、152/152 ok（145 条路径 + 场景，155 s、69 个进程）；`stale_decision` 通过；`protocol_robustness` 26/26；`snapshot_consistency --boundaries 20` 进程内与跨进程都 20/20 逐字相同；`peek_consistency` 40 次：地图 30/30、战斗奖励 15/15（1 场实打死亡跳过）、事件 10/10、peek 后存档 40/40 逐字相同；`combat_not_started` 5/5；`python/tests` 96 项通过（27 项因缺 torch 跳过）。

**存档比对**：本轮所有外壳运行都经保护层，前后存档目录 5308 项、mods 目录 503 项、模组用户目录 75 项。只有一次有差异：`push` 模式 A/B 小批运行期间，**另一个任务**从离线拷贝的游戏程序起了无界面的 `Slay the Spire 2` 进程（不是本任务起的，没有碰它），保护层报存档目录 `logs/` 下 godot 日志轮转（新增 2 个、删除 2 个日志文件，时间与那个进程启动一致），运行结束时也检测到游戏进程在跑；随后的 `pause` 批被保护层拒绝启动。没有还原任何文件；等那个进程退出后重跑 `pause` 批与全部自检，比对均无差异。

## 16. 集成 dec02 的外壳改动（2026-12-02，分支 `integration/dec02`）

核实与验证数字见 [`../plan/integration-dec02.md`](../plan/integration-dec02.md)。原有字段与命令语义不变，下面只列新增与行为变化。

- **第三幕双首领的第一只**：外壳照原版模组 `ActEndingBossPolicy.ResolveHpRelief` + `SolverController`（`IsNonFinalAct3Boss`）的同一判定——首领房、`actIndex ≥ 2`、最后一幕、这一幕有第二只首领、当前遭遇不是第二只——在发给常驻句柄的策略里填 `isNonFinalAct3Boss: true`。调用方在 `solve_combat` 的 `policy` 里显式给了这个键就不覆盖。按遭遇判定，所以 `debug_enter_room Boss` 进去解第一只首领同样成立。因为写在策略里，这一场的 `policy` / `policy_sha` 也跟着变（旧构建解出的这类场次的 `cached_route` 会被拒绝、重新求解）。战斗日志新增 `is_non_final_act3_boss`（实际发给内核的值）与 `is_non_final_act3_boss_auto`（外壳自己的判定）。
- **战斗日志新增**：`start_enemy_max_hp`（开战时全部敌人的最大生命合计）、`end_enemies`（战斗结束 / 中止那一刻还在战斗里的敌人，每项 `{id, hp, maxHp, alive}`；死掉的敌人已被游戏移出，打赢时通常为空数组）、`end_enemy_hp` / `end_enemy_max_hp`（`end_enemies` 的合计）、`end_enemy_hp_ratio`（`end_enemy_hp` ÷（`start_enemy_max_hp` + 战斗中新出现、结束时还在的敌人的最大生命），没有敌人时 0）、`turns_played`（`CombatState.RoundNumber`）。取不到时 `end_enemies` 为 null 并多一个 `end_enemies_error`。
- **`restore`**：清掉上一条分支 `peek` 的记录（原来会记进恢复后第一步的 `peek` 字段）；快照带步号时把步号还原（观测 `step`、轨迹记录 `step` 从快照那一步接着数），旧快照 / 旧导出数据没有步号时沿用进程里的值（同旧行为）；`restore data` 恢复成角色 / 种子 / 模式 / 进阶不同的另一局时，先写尾记并关掉旧局的日志，之后不写日志，直到下一次带 `log_dir` 的 `reset`。
- **`snapshot export`** 的 `data` 多一个 `stepNo`（`formatVersion` 仍是 1；旧外壳读到它会忽略）。
- **`close_logs`**：写尾记（还没写过的话）并关掉本局的两份日志；调用方要把日志文件改名 / 搬走之前先调（束搜索最终轨迹重走 `beam.trajectory_replay` 已经这么做，旧外壳报 `unknown_command` 时照旧）。
- **常驻句柄的建句柄配置**：缺省 `{"maxPooledResourceSets":1,"retainNodeLimit":30000}`（单次求解展开超过 3 万节点就在求解结束后释放留着的搜索资源），`reset` 时再 `Trim` 一次。只影响资源复用，不影响结果。环境变量 `LAPLACE_SHELL_RESIDENT_CONFIG` 可改：给一段 JSON 原样传给句柄，给 `none` = 旧行为（不封顶）。`stats.handle` 里能看到 `config` / `trims` / `autoTrims`。
- `stats.timings` 的格式不变（`n`、`total`），内部只留汇总不留逐次列表。

