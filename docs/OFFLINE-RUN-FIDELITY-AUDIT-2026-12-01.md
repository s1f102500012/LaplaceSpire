# 离线整局与正式游戏的保真度审计（v0.114.0，2026-12-01）

分支 `audit/offline-run-fidelity`。只读审计：读反编译源码与摸底代码，写本文档；没有改代码、没有编译、没有跑任何宿主或游戏。

对象：离线宿主（`tools/laplace-host-spike/`，做法见 `LAPLACE-HOST-SPIKE-2026-12-01.md`）用 v0.114.0 `sts2.dll` 推进整局时，与**正式游戏**（TestMode 关、有界面节点、读玩家进度存档）在「规则与随机数」上的差别。

资料来源：
- 反编译源码：主工作副本的 `.local/decompiled/`（下文路径省略 `MegaCrit.Sts2.Core.` 前缀，例如 `Rooms/MerchantRoom.cs:70`）。
- 摸底代码：`tools/laplace-host-spike/BorrowedAlphaDefect.cs`、`RunShell.cs`；上游宿主 `upstream/CombatSolver/tools/search/OfflineSearchHarness/GameBootstrap.cs`。
- AlphaDefect（MIT）本机只读副本：`engine/Sts2Headless/FidelityPatches.cs`、`HeadlessFixes.cs`、`engine/audit/v0.111.0/testmode-branches.txt`（它的 TestMode 方法清单，132 行）、`zh/M1验证报告.md`。它的 `game-v0.114.0/` 目录里这两个补丁文件与顶层逐字相同，没有为 v0.114.0 重新审计 TestMode 分支。

标注约定：**读码** = 读反编译源码确认；**推断** = 没有验证的判断；**需实跑** = 只有实际跑一次（多数要在正式游戏里）才能确认，给出最小验证办法但本轮没有跑。

---

## 1. 测试模式分支全表

### 1.1 范围与计数

搜索 `TestMode.IsOn` / `TestMode.IsOff` / `TestMode.AssertOn` / `TestMode.AssertOff`，另查了同类开关：

- `Helpers/NonInteractiveMode.IsActive`：`TestMode.IsOn` 时恒为真，否则看 `AutoSlayerCheck()`（自动测试器）。它是 TestMode 的派生开关，用在 `ActionExecutor`、`GameAction`、`CombatManager.Pause/Unpause/WaitForUnpause`、`Cmd.Wait`、`SfxCmd`、音乐控制器。
- 测试注入点（不读 TestMode，但只在测试里被设置）：`RewardsSet.testSelector`、`CardSelectorStack.SetTestSelector`、`RestSiteOption.generateForTests`、`RunManager.TestFadeIn/TestFadeOut`、`RunManager.ForceDiscoveryOrderModifications`、`RunManager.debugAfterCombatRewardsOverride`。摸底工具用了前两个。
- 其余无头 / 调试标志（`DisplayServer.GetName`、`CommandLineHelper.HasArg`、`Engine.IsEditorHint`、`OS.HasFeature`）在逻辑层只出现在主菜单、联机入口、后台限帧、编辑器，不在局内规则路径上（读码）。

计数（读码，按源码行）：

| 范围 | 行数 | 文件 | 方法 |
|---|---|---|---|
| 全部命中 | 411 | 293 | — |
| 界面层（`Nodes` 命名空间，含 `MegaCrit.sts2.Core.Nodes.TopBar`） | 263 | 203 | — |
| 逻辑层 | 146（另 2 行是 `TestMode.cs` 的注释） | 89 | 138 |

界面层 263 处离线全部不执行（节点不实例化），归第 1 类；绝大多数是 `Create` / `ShowScreen` 在 TestMode 下返回 null。其中与规则有关、需要记住的：`NRewardsScreen.OnProceedButtonPressed`（跳过奖励时 TestMode 不弹教学）、`NCardRewardSelectionScreen.ShowScreen` 返回 null（于是 `CardReward.OnSelect` 走选牌器路径）、`NMapPoint`/`NMapScreen` 的地图教学门槛。这些放在第 2 节讨论。

逻辑层 138 个方法的分类（一个方法可能同时属于多类，按主类计数，括号里注明兼类）：

| 类别 | 方法数 |
|---|---|
| ① 只影响界面、动画、等待、音效、日志、资源、测试专用接口 | 112 |
| ② 影响游戏内容或选择结果 | 11 |
| ③ 影响随机数消耗次数或随机数流（其中 3 个也改变内容） | 4 |
| ④ 影响存档 / 写盘 / 网络 / 统计上报 | 11 |

### 1.2 ②③④ 逐条

「会不会走到」指离线跑整局（摸底工具的开局方式、v0.114.0 内容）时会不会执行到这段。「摸底处理」对照 `BorrowedAlphaDefect.cs` 与 `RunShell.cs`。

#### ③ 影响随机数（4 处）

| # | 位置 | TestMode 下 | 正式模式下 | 会走到 | 摸底处理 | 建议 |
|---|---|---|---|---|---|---|
| R1 | `Entities.Merchant/MerchantPotionEntry.CalcCost`（`:66`） | 药水价格取基价 | 再乘 `PlayerRng.Shops.NextFloat(0.95,1.05)`，**多抽一次 Shops 流** | 每个商店 3 次 | 已处理（执行期间关 TestMode） | 保留 |
| R2 | `Models.Relics/Cauldron.GenerateRewards`（`:40`，兼②） | 固定 5 瓶测试药水 | `new PotionReward(owner)`，生成时抽玩家级 Rewards 流 | 拿到大锅时 | 已处理 | 保留 |
| R3 | `Models.Relics/CallingBell.GenerateRewards`（`:39`，兼②） | 固定 Anchor / GremlinHorn / MummifiedHand | 按普通 / 罕见 / 稀有各从遗物袋头部取 1 件（改遗物袋，之后宝箱、精英的遗物随之错位） | 拿到召唤铃时 | 已处理 | 保留 |
| R4 | `Models/ActModel.GetRandomList`（`:576`，兼②） | 每个幕位都从已解锁的幕里 `rng.NextItem` | 已解锁、非默认、玩家进度 `DiscoveredActs` 里**没有**的幕**直接选中**，该幕位不抽 `act_selection` 流 | 每局开局一次（摸底 `StartNew` 直接调它，TestMode 开） | **未处理** | 新开局要照正式语义：执行期间关 TestMode，并让 `SaveManager.Progress.DiscoveredActs` 等于玩家进度存档（见第 3 节）。只从玩家已开局的存档恢复时不需要（幕已写在存档里） |

#### ② 影响内容或选择结果（11 处）

| # | 位置 | TestMode 下 | 正式模式下 | 会走到 | 摸底处理 | 建议 |
|---|---|---|---|---|---|---|
| C1 | `Commands/CardSelectCmd.FromChooseABundleScreen`（`:815`） | 永远 `bundles[0]` | 弹 `NChooseABundleSelectionScreen` 由玩家选 | 是：唯一调用者是先古之民遗物 `ScrollBoxes.AfterObtained`（摸底里静默猎手开局就选了它） | **未处理**（补丁行被注释） | 照 AlphaDefect `FakeScreens` 做成决策点，执行期间关 TestMode、用假界面返回所选包。卡包本身先用 Rewards 流生成，选哪包不改随机数，只改牌组（读码） |
| C2 | `Runs/RunManager.ShouldApplyTutorialModifications`（`:844`） | 恒 false | 标准模式、非自定义局恒 true → `GenerateRooms` 里对每幕调 `ApplyDiscoveryOrderModifications`：本幕 `BossDiscoveryOrder`（每幕 3 个首领）里**第一个没见过的**首领替换本幕首领；第一幕在 `NumberOfRuns == 0` 时把前几场遭遇、事件、精英换成固定顺序 | 每局开局一次 | **未处理** | 用 `UnlockState.all` 时所有遭遇都算见过、局数很大，正式分支也不改任何东西，所以**全解锁下无害**（读码）。换成真实解锁状态后必须走正式分支。注意：最后一幕的第二首领（进阶 DoubleBoss）在替换之后用 UpFront 流抽，排除的是替换后的首领，抽取次数不变、结果可能变 |
| C3 | `Runs/RunManager.TryGetRoomTypeForTutorial`（`:1096`） | 跳过 | 单人、玩家进度 `NumberOfRuns == 0` 时，`Unassigned` 点强制为事件 | 只有玩家第一局 | 未处理 | 记录即可；外壳拒绝规划「第一局」或照正式分支 |
| C4 | `Rewards/RewardsSet.Offer`（`:173`） | 调 `testSelector`；没有时自动逐个领全部 | `NRewardsScreen.ShowScreen`，玩家逐个点 | 每个奖励组 | 已用 `testSelector` 接管（挂起、按策略逐个 `SelectLocalReward`） | 奖励生成在 `GenerateWithoutOffering`，在分支之前，两边一样（读码）。差别在界面约束，见第 2 节 U3/U4 |
| C5 | `Rooms/MerchantRoom.Exit`（`:70`） | 直接返回 | `MerchantSynchronizer.OnMerchantExited`：把没买的牌 / 遗物 / 药水写进本层地图点历史 | 每次离开商店 | 已处理 | 保留。历史不影响规则（推断），但影响存档逐字比较 |
| C6 | `Models.Powers/RollingBoulderPower.AfterPlayerTurnStart`（`:35`） | 对全部可攻击敌人**一次** `CreatureCmd.Damage` | 由特效节点逐个命中时**各自**调一次 `DoDamage`，再 `Task.WhenAll` | 打出卡牌「滚石」后每回合；战斗内 | 未处理（战斗内，摸底的战斗由 Rust 求解 + 回放在 TestMode 下执行） | 多目标时伤害结算的次数与先后不同，受伤触发、击杀判定次序可能不同（推断）。需实跑对照；修法是 TestMode 下改成按敌人顺序逐个 `DoDamage`（要先确认正式游戏的命中顺序） |
| C7 | `Commands/CreatureCmd.Kill`（`:676`，兼④） | 玩家全死时只 `LoseCombat` | 另调 `RunManager.OnEnded(false)`（进度、跑局历史、统计上报、删当前存档）并弹结算界面 | 玩家死亡时 | 未处理 | 死亡对规划是终局，规则上无影响；外壳要自己识别死亡、不依赖 `OnEnded` |
| C8 | `Models.Relics/LargeCapsule.GetStrikeForCharacter` | 角色为测试角色 Deprived 时给铁甲的打击 | 按角色牌池 | 否（Deprived 不可选） | — | 无需处理 |
| C9 | `Models.Relics/LargeCapsule.GetDefendForCharacter` | 同上（防御） | 同上 | 否 | — | 无需处理 |
| C10 | `Models.Relics/ScrollBoxes.GetCardPool` | Deprived 用铁甲牌池 | 角色牌池 | 否 | — | 无需处理 |
| C11 | `Entities.RestSite/RestSiteOption.Generate`（`:55`） | `generateForTests` 非空时用它 | 正常生成 | 摸底没有设置该钩子，走正常分支 | 等价 | 无需处理 |

#### ④ 存档 / 写盘 / 网络 / 统计（11 处）

| # | 位置 | TestMode 下 | 正式模式下 | 对规划的影响 |
|---|---|---|---|---|
| S1 | `Saves/SaveManager.ConstructDefault` | `MockGodotFileIo` | 真实账号目录 | 上游宿主直接 `MockInstanceForTesting(内存存档)`，不经这里 |
| S2 | `Saves/SaveManager.IncrementNumReloads`（`:339`） | 只给存档对象 `NumReloads+1`，不写盘 | 写盘 | 只是计数字段（摸底指纹已剔除） |
| S3 | `Platform.Null/NullLeaderboardStrategy.Read` / `S4 .Write` | 空 / 不写 | 读写 `leaderboards.save` | 每日挑战才用 |
| S5 | `Multiplayer.Game/ChecksumTracker.CompareChecksums` / `S6 .LogStateDivergence` | 不报错、不上报 Sentry | 报错并上报 | 联机才用 |
| S7 | `Runs/RunManager.InitializeShared`（`:526`、`:543`） | `ChecksumTracker`、`CombatReplayWriter` 关 | 开 | 回放写盘与校验，不改规则 |
| S8 | `Runs/RunManager.UpdateRichPresence` | 返回 | 平台在线状态 | 无 |
| S9 | `Runs/RunManager.UpdatePlayerStatsInMapPointHistory`（`:1905`） | 返回 | 进新格前把当前金币 / 生命 / 上限写进地图点历史 | 只进存档与历史（读码：逻辑层没有读这三个字段的规则）。**离线存档与正式存档逐字不同的来源之一**，摸底未处理 |
| S10 | `Helpers/OneTimeInitialization.ExecuteVeryEarly` | `InitSettingsDataForTest` | 读设置文件 | 上游宿主不走这条启动路径 |
| S11 | `Localization/LocManager.SmartFormat`（`:296`） | 文本格式化出错**直接抛异常** | 记日志、上报 Sentry、继续 | 不改规则，但离线可能因为文本错误中断一条正式游戏能走通的路径（推断；上游宿主已把 `LocString.GetFormattedText` 打成桩，多数路径不到这里） |

另有 C7（死亡时的 `OnEnded`）兼属本类。

#### ① 中值得单独记的几处

都不改规则，但会改变**执行方式**或容易被误判：

- `NonInteractiveMode.IsActive`：TestMode 下 `ActionExecutor` 对每个动作 `await readyAction.Execute()` 后直接收尾；正式模式挂 `JustBeforeFinished` / `AfterFinished` 事件、动作可在中途暂停（`ActionExecutor.cs:140`）。`CombatManager.Pause/Unpause/WaitForUnpause` 在 TestMode 下是空操作。两种调度下，由 `TaskHelper.RunSafely` 发出、不被等待的任务（遗物「改奖励后」钩子、卡牌奖励重算等）与主动作的交错次序可能不同（推断，需实跑，见 4 节 D5）。
- `GameActions/MoveToMapCoordAction.ExecuteAction`：TestMode 直接 `EnterMapCoord`；正式经 `NMapScreen.TravelToMapCoord` 播完路径动画后同样 `EnterMapCoord`。等价（读码）。
- `Commands/MapCmd.SetBossEncounter`：TestMode 不调 `InvokeMapChanged`；该事件只有地图界面订阅（读码），等价。
- `Rooms/MerchantRoom.EnterInternal`：只在 Blitz 模式有 TestMode 分支，标准模式等价。
- `Entities.Merchant/MerchantEntry.OnTryPurchaseUnsynchronized`：正式模式多一个「跑局不在进行中就返回」的保护，局内等价。
- `Saves.Managers/ProgressSaveManager.SeenPopup`：TestMode 恒真（教学弹窗视为已看）；逻辑层用到教学标记的地方（`CombatManager:630`、`CardPileCmd:1214`）都只决定弹不弹界面。
- 测试专用写接口（`SneckoEye`/`FakeSneckoEye`/`SneckoOil`/`ConfusedPower`/`Slither` 的 `TestEnergyCostOverride`、`AbstractModel`/`CardModel` 的 `NeverEverCallThisOutsideOfTests_*`、`RunRngSet.GetMockInstance`）：离线不调用。
- `CombatState.GodotTimerTask`、`ActionExecutor.WaitForUnpause`：TestMode 用真实时间的 `Task.Delay`。只影响墙钟，静默判定可能提前返回（摸底文档 7.13 已记）。

### 1.3 与 AlphaDefect（v0.111.0 清单）逐条对照

AlphaDefect 的清单是 IL 扫描「逻辑层调用 `TestMode.IsOn/IsOff` getter 的方法」，v0.111.0 版 132 行（含 `TestMode` 自身 3 行）。它的正式模式补丁共 5 处（M1 报告写 4 处，后来加了药水定价）。

**它打了补丁的 5 处在 v0.114.0 的情况（读码）：**

| AlphaDefect 补丁 | v0.114.0 还在吗 | 位置 | 摸底 |
|---|---|---|---|
| `Cauldron.GenerateRewards` | 在，分支不变 | `Models.Relics/Cauldron.cs:40` | 已打 |
| `CallingBell.GenerateRewards` | 在，分支不变 | `Models.Relics/CallingBell.cs:39` | 已打 |
| `MerchantRoom.Exit` | 在，分支不变（v0.113 起货架移到 `MerchantSynchronizer`） | `Rooms/MerchantRoom.cs:70` | 已打 |
| `CardSelectCmd.FromChooseABundleScreen` | 在，分支不变 | `Commands/CardSelectCmd.cs:815` | **没打** |
| `MerchantPotionEntry.CalcCost` | 在，分支不变 | `Entities.Merchant/MerchantPotionEntry.cs:66` | 已打 |

AlphaDefect M1 报告另记「`FromChooseACardScreen` 测试分支把最少选择数固定为 0」。v0.114.0 里这已不是 TestMode 分支：只要装了选牌器（测试选牌器或本地选牌器），就调 `GetSelectedCards(cards, 0, 1)`，不看 `canSkip`（`CardSelectCmd.cs:84`、`:95`）。见第 2 节 U9。

**清单里有、AlphaDefect 没打补丁、但会改内容的 3 处**（它做训练，不关心玩家进度，所以没处理）：`ActModel.GetRandomList`（R4）、`RunManager.ShouldApplyTutorialModifications`（C2）、`RunManager.TryGetRoomTypeForTutorial`（C3）。对「照着正式游戏走」的规划，前两处是要紧的（第 3 节）。

**方法级差异**（用脚本把 v0.114.0 每个命中归到所在方法，与 v0.111.0 清单比）：

- v0.114.0 有、v0.111.0 清单没有：`EvolveRestSiteOption.OnSelect`（v0.113 新的休息选项，只控制进化动画）、`MerchantEntry.OnTryPurchaseUnsynchronized`（新保护）、`MerchantRoom.EnterInternal`（Blitz）、`PreloadManager.EnsureAtlasesLoaded`、`Vakuu.GetAssetPaths`、`WelcomeToWongos.OnRoomEnter`（音乐）、`JoinFlow.Begin`（日志级别）；改名：`LordsParasol.PurchaseEverything` → `PurchaseEverythingLocked`、`Tunneler.BelowMove` → `FromBelowMove`；`SneckoEye`/`FakeSneckoEye`/`SneckoOil`/`ConfusedPower` 的测试写接口用的是 `AssertOn`（AlphaDefect 只扫 getter，原清单本来就不含）。**全部属第 1 类，没有新增改规则的分支。**
- v0.111.0 清单有、v0.114.0 没有：`CardSelectCmd.Reset`（v0.113 起选牌器挂到每局的 `CardSelectorStack`，此方法已删）。
- 其余 120 余个方法位置与语义未变。

---

## 2. 界面节点承担的逻辑

主流程：战斗胜利 → 奖励 → 回地图 → 进房间（各类型）→ 离开房间 → 换幕 → 整局结束 / 死亡。下表「正式触发」指正式游戏里由哪个界面节点 / 回调触发；「等价」只判规则与随机数消耗，读码判断。

| # | 动作 | 正式触发与先后次序 | 离线摸底怎么补 | 等价？ | 风险 |
|---|---|---|---|---|---|
| U1 | 发战斗奖励 | `CombatManager.EndCombatInternal` 依次：`AfterCombatEnd` → `room.OnCombatEnded`（算金币比例）→ `AfterCombatVictory` → `MarkPreFinished` → **`SaveRun(room)`** → `UpdateProgressAfterCombatWon` → `CombatWon` 事件 → `ActionExecutor.Unpause` → 设 `NotInCombat` → `CombatEnded` 事件。`CombatWon` 的订阅者 `NCombatUi.OnCombatWon` → `ShowRewards`：先等死亡动画（`Cmd.CustomScaledWait`），**再** `room.OfferRoomEndRewards()` | `SpikeUiFlows.OnCombatWon` 在 `CombatWon` 里**同步**调 `OfferRoomEndRewards` | 是（推断） | 离线的奖励生成发生在 `Unpause`、`CombatEnded` 订阅者之前，正式游戏在之后。读码查了 `CombatEnded` 的逻辑层订阅者（`RewardSynchronizer`、`NetCombatCardDb`）和唯一的 `BeforeCombatRewardOffered` 实现（`LastingCandy`），都不抽随机数。需实跑才能完全排除 |
| U2 | 奖励的生成时机 | 战斗奖励在 `OfferRoomEndRewards` → `RewardsCmd.GenerateForRoomEnd`（`WithRewardsFromRoom` + `GenerateWithoutOffering`）时生成，不是胜利瞬间、也不是打开界面时；宝箱额外奖励同理（`DoExtraRewardsIfNeeded`）。生成在 `SaveRun(room)` **之后**，读档重进会用存档里的随机数状态重新生成（`StartPreFinishedCombat`） | 同一入口 | 是（读码） | 无 |
| U3 | 领奖励 | `NRewardButton.GetReward` → `RewardsSetSynchronizer.SelectLocalReward`；`NRewardsScreen` 建按钮时对每个奖励调 `MarkContentAsSeen`（只写进度「已见」） | 逐个 `SelectLocalReward`，按列表顺序；药水栏满就跳过药水 | 规则等价；**动作空间不全** | ① 领取**顺序**会改结果：未领的 `CardReward` 订阅了 `Player.RelicObtained`，先领改卡牌奖励的遗物再开卡牌奖励，选项会被改（`CardReward.OnRelicObtained`）。外壳固定按列表顺序，规划器要把顺序当选择。② 药水栏满时正式玩家可先丢药水再领，摸底直接放弃。③ 卡牌奖励的备选项（跳过、重抽、`Hook.ModifyCardRewardAlternatives` 加的选项）摸底的选牌器从不选 |
| U4 | 跳过与不领 | 终结奖励界面点「跳过 / 继续」= `ProceedFromTerminalRewardsScreen`，**不**调 `SkipLocalRewardsSet`；没领的奖励要到下次进格时 `ExitCurrentRoom` → `RewardsSetSynchronizer.BeforeLeavingRoom` 才 `OnSkipped`（写历史）。非终结界面（召唤铃、事件奖励等）的「继续」= `SkipLocalRewardsSet`。卡牌奖励**打开后点跳过**（`EndSelectionAndDoNotCompleteReward`）会执行 `RelicObtained -= OnRelicObtained`，奖励按钮保留；**从不打开**则一直订阅到离开房间 | 卡牌奖励的「跳过」= 不打开（`continue`）；终结组只 `Proceed`；非终结组未完成时 `SkipLocalRewardsSet` | 部分 | 「打开后跳过」与「不打开」在之后又拿到改卡牌奖励的遗物时结果不同（读码）。另：`RewardsSet.WithSkippingDisallowed`（`NeowsBones`）的「不许跳过」**只由界面执行**（`NRewardsScreen` 禁用跳过按钮）；摸底对非终结组会 `SkipLocalRewardsSet`，能走出正式游戏走不出的路线 |
| U5 | 回地图 | 普通房 `ProceedFromTerminalRewardsScreen` → `Proceed()`（标准模式只开地图界面，无状态改动）；首领房 `ActChangeSynchronizer.SetLocalPlayerReady()`；双首领第一只之后 `Proceed` 去第二只；不给奖励的遭遇等 1 秒后 `ProceedFromTerminalRewardsScreenAsync`。事件内开战打完走 `ResumePreviousRoom` | 同（`RunShell.Settle` 里的分支） | 是（读码） | `Hook.ShouldProceedToNextMapPoint` 只由界面执行（`NMapScreen.SetTravelEnabled`、`NRewardsScreen`）；v0.114.0 没有任何实现覆盖它（读码），目前无影响，模组或后续版本加了就会漏 |
| U6 | 选下一格 | `NMapPoint` 点击 → `MapSelectionSynchronizer.OnLocalPlayerVotedFor` → `VoteForMapCoordAction` → 票齐后 `MoveToMapCoord`（从同步器自带的 `map_point_selection` 随机数里挑一票；单人只有一票，结果确定，该流不在存档里）→ `MoveToMapCoordAction` → `NMapScreen.TravelToMapCoord` → `EnterMapCoord`。可走格由 `NMapScreen.RecalculateTravelability` 用 `MapTravel.GetTravelablePointsFrom` 算 | 直接排 `VoteForMapCoordAction`，可走格照抄同一套规则 | 是（读码） | 无 |
| U7 | 进战斗房 | `CombatRoom.EnterInternal` 全在逻辑层 | 无需补 | 是 | 无 |
| U8 | 事件房 | `NEventRoom.OptionButtonClicked`：非「继续」选项 `EventSynchronizer.ChooseLocalOption`，「继续」直接 `option.Chosen()`；先古之民台词在 `NEventRoom` 里用 `Rng.Chaotic` 选（不碰规则流，读码）。事件完成时 `EventRoom` 自动存档 | 同 | 是（读码） | 需要假界面的事件（Crystal Sphere、FakeMerchant）和可取消选牌（见 U9）未覆盖 |
| U9 | 选牌（事件、休息锻造、商店删牌、开战遗物等） | 选牌界面（`NDeckCardSelectScreen` 等），带 `CardSelectorPrefs.Cancelable`；三选一界面带 `canSkip` | 测试选牌器：取前 `max(min, min(1,max))` 张 | 规则等价；**动作空间不同** | 测试选牌器接口只有 min/max：不能「取消」；`FromChooseACardScreen` 在选牌器路径上恒为 min=0（不看 `canSkip`），选牌器可以「不选」而正式界面不行。另：选牌器路径不调 `ReserveChoiceId`（只影响编号，摸底指纹已快进编号） |
| U10 | 商店 | 进店 `MerchantRoom.EnterInternal` → `MerchantSynchronizer.OnMerchantEntered` **在逻辑层生成货架**（抽 Shops 流、遗物袋尾部）；删牌位在 `MerchantInventory` 初始化时已按 `ShouldAllowMerchantCardRemoval` 设为已用；购买 `NMerchantSlot` → `MerchantSynchronizer.PurchaseLocalEntry` → `TryPurchaseEntryWithIdUnsynchronized` → `OnTryPurchaseUnsynchronized`；离开 `NMerchantRoom` → `Proceed()`；结算在下次进格时 `MerchantRoom.Exit` | 直接调 `OnTryPurchaseUnsynchronized`；进店时再判一次删牌并 `SetUsed` | 是（读码） | 摸底的 `SetUsed` 是多余的（v0.114.0 初始化已做，`MerchantInventory.cs:156`），无害。污秽药水扔商人要商人按钮节点（AlphaDefect `HeadlessFixes` 有做法），未覆盖 |
| U11 | 休息处 | 进房 `RestSiteSynchronizer.BeginRestSite` 生成选项；`NRestSiteButton` → `ChooseLocalOption`；`Hook.ShouldDisableRemainingRestSiteOptions` 为假时**剩余选项可继续选**；离开 `NRestSiteRoom` → `Proceed()`；`Exit` 里 `BeforeLocalRestSiteExited`/`AfterAllRestSitesCompleted` | 选一次就标记完成 | 规则等价；动作空间不全 | 能多选的情况（遗物允许）摸底只选一次 |
| U12 | 宝箱 | 进房 `TreasureRoom.EnterInternal` → `BeginRelicPicking`：**进房就抽**遗物稀有度（`TreasureRoomRelics` 流）并从遗物袋头部取；点箱子 `NTreasureRoom.OpenChest` → `DoNormalRewards`（金币）→ `DoExtraRewardsIfNeeded`（等本地奖励组领完）→ 选遗物；`RelicsAwarded` → `NTreasureRoomRelicCollection.AnimateRelicAwards`：排序、动画、`RelicCmd.Obtain`、其他玩家 `MoveToFallback`；空箱子在 `AnimIn` 里 `CompleteWithNoRelics`；单人 2.5 秒后可「跳过遗物」（`SkipRelicLocally`） | 同顺序；`OnRelicsAwarded` 照抄逻辑部分（不等动画）；空箱子只在列表非空为零时调 `CompleteWithNoRelics` | 是（读码） | 跳过遗物的分支摸底没走（动作空间）。空箱子时 `CurrentRelics` 为 null，摸底不调 `CompleteWithNoRelics`，该方法只发空事件并置 null，无状态差别 |
| U13 | 离开房间 | `EnterMapPointInternal`：`UpdatePlayerStatsInMapPointHistory`（TestMode 跳过）→ `ExitCurrentRooms`（每层先 `BeforeLeavingRoom` 跳过未领奖励，再 `room.Exit`）→ **自动存档 `SaveRun(null)`** → 掷房型 → 建房、追加地图历史 → 进房 | 同一入口（`MerchantRoom.Exit` 已关 TestMode） | 是，除 S9 只影响历史 | 快照点问题见摸底文档 3.2 |
| U14 | 自动存档时机 | 三处：进格时（旧房已退、新房未建、未掷房型）、战斗胜利时（奖励生成之前）、事件完成时 | `ShouldSave=false`，内存存档 | 不改规则 | 玩家在正式游戏里退出重进：从进格存档读回会重掷同一个房型、重建同一个货架 / 宝箱（随机数状态在存档里）；从战斗胜利存档读回会重新生成同一组奖励（读码）。规划不必假设玩家不读档，但「读档后重领已领的奖励」这类正式游戏行为不在离线模型里 |
| U15 | 换幕 | `NRewardsScreen` 首领分支 → `ActChangeSynchronizer.SetLocalPlayerReady` → `EnterNextAct`；最后一幕 → `TheArchitect` 事件 → `WinRun` → `OnEnded(true)` | 同；第三幕和 `WinRun` 未实测 | 是（读码） | `TheArchitect` 的台词用玩家进度（胜场）和事件流挑选，只影响台词 |
| U16 | 死亡 | `CreatureCmd.Kill`：全员死亡 → `LoseCombat`，正式模式再 `OnEnded(false)` + 结算界面（C7） | 只 `LoseCombat` | 规则等价 | 外壳要自己判死亡 |

**不等价或有风险的条目汇总**：U3（领取顺序、药水栏满、卡牌奖励备选项）、U4（「打开后跳过」与「不打开」不同；`NeowsBones` 不许跳过只由界面执行）、U9（不能取消；选牌器路径恒可不选）、U11（休息处多选）、U12（跳过遗物）、U1（奖励生成相对 `Unpause`/`CombatEnded` 提前，推断等价）。其中 U4 的「不许跳过」和 U9 的「恒可不选」会让离线走出**正式游戏走不出**的路线，其余是离线**少了**正式游戏能走的路线。

---

## 3. 开局与进度状态的影响

### 3.1 状态从哪来

- **`UnlockState`**：三样东西——已揭示的纪元（时间线 epoch）、见过的遭遇（玩家进度 `EncounterStats` 的键，胜负都算）、局数 `NumberOfRuns`。
  - 正式开局：`StartRunLobby` 用玩家进度构造（`new UnlockState(ProgressState)`），每日挑战用 `UnlockState.all`；`Player.CreateForNewRun(character, unlockState)` 存在每个玩家上，`RunState.UnlockState` 是所有玩家的并集。
  - **随存档保存**：`SerializablePlayer.UnlockState`，读档时 `Player.FromSerializable` 用 `UnlockState.FromSerializable` 还原（存档里没有时退回 `all`）。所以一局开始后，它就**冻结在这局的存档里**。
  - 摸底开局：`UnlockState.all`（全部纪元、全部遭遇已见、局数 999999999）。
- **进程级进度 `SaveManager.Progress`**（离线是内存里的默认值）：局内规则只在少数地方直接读它（读码，逐处列在 3.2）。
- 「首次见到」（`MarkCardAsSeen` / `MarkRelicAsSeen` / `MarkPotionAsSeen`、`discovered_*`）：读码确认只写进度与跑局存档字段，逻辑层没有据此改规则的地方（`WuppysLoyaltyPower` 只用于标题文本）。

### 3.2 哪些进入卡池 / 遗物池 / 药水池 / 事件池 / 遭遇池或影响随机数

| 入口 | 读什么 | 影响（读码） |
|---|---|---|
| 选幕 `ActModel.GetRandomList` | `IsUnlocked`（如 `Underdocks` 要 `UnderdocksEpoch`）；正式模式还读 `Progress.DiscoveredActs` | 哪几幕、该幕位抽不抽 `act_selection` 流（R4） |
| `RunManager.GenerateRooms` 共享先古之民 | `UnlockState.SharedAncients`（`Darv` 要 `DarvEpoch`） | 列表长度决定 `UnstableShuffle` 与 `NextInt(count+1)` 的抽取，**之后整条 UpFront 流错位** |
| `ActModel.GenerateRooms` 事件表 | `Event1Epoch`/`Event2Epoch`/`Event3Epoch` 未揭示则删掉对应事件 | 事件列表长度变 → 洗牌抽取次数变 → **同一 UpFront 流上之后的普通战、精英、首领、先古之民全部错位** |
| 同上 先古之民 | 各幕 `GetUnlockedAncients`（`Neow` 要 `NeowEpoch`、`Orobas` 要 `OrobasEpoch` 等） | 先古之民候选与抽取 |
| `ApplyDiscoveryOrderModifications`（正式模式） | `HasSeenEncounter`（每幕 3 个首领的发现顺序）、`NumberOfRuns == 0`（第一幕固定顺序） | 首领替换、第一局固定遭遇（C2） |
| `SetStartedWithNeowFlag` | `NeowEpoch` | 第一幕开局有没有先古之民房 |
| 共享遗物袋 `SharedRelicGrabBag.Populate` / 玩家遗物袋 | `SharedRelicPool.GetUnlockedRelics`（`Relic1/2/3Epoch`）、角色遗物池（`<角色>3Epoch`/`6Epoch`） | 遗物袋内容与洗牌（UpFront 流） |
| 卡池 `CardPoolModel.GetUnlockedCards` → `FilterThroughEpochs` | 各角色池与无色池的纪元 | 战斗奖励、商店、事件、**战斗内随机生成牌**（发现、各类药水、Distraction、Jackpot 等几十处）的候选列表 → 同一次抽取得到不同的牌 |
| 药水池 `PotionFactory` | `SharedPotionPool`（`Potion1/2Epoch`）、角色药水池（`<角色>4Epoch`） | 药水掉落、商店药水 |
| `ScrollBoxes.CanGenerateBundles` / 卡包 | 解锁的普通 / 罕见牌数 | 能否出现、卡包内容 |
| 问号房 `UnknownMapPointOdds.Roll` | `NumberOfRuns == 0` | 第一局前两个问号必为事件、第三个必为战斗 |
| 教学奖励 `RewardsSet.TryGenerateTutorialRewards`、`TreasureRoomRelicSynchronizer.TryGetRelicForTutorial`、`TryGetRoomTypeForTutorial` | `NumberOfRuns == 0`（和纪元数为 0、铁甲） | 只第一局 |
| `WelcomeToWongos.CheckObtainWongoBadge` | `Progress.WongoPoints`（跨局累计） | 累计跨过 2000 点时多给一件 `WongoCustomerAppreciationBadge` 遗物（该遗物本身无效果，但会占遗物栏、计入遗物数） |
| `TheArchitect.LoadDialogue`、`Vakuu.CalculateVars`、`LoomingFruit.IconBaseName`、`TestSubject` 标题 | 进度胜场 / 访问次数 / 唯一 ID | 只影响台词、文本、图标 |
| 进阶上限 `StartRunLobby` | 角色 `MaxAscension` | 开局时能选的进阶，规划者指定即可 |

### 3.3 结论

**用全解锁开局规划出的路线，放到「不是全解锁」的真实存档上一般不成立。** 只要玩家缺任何一个事件纪元、共享先古之民纪元，UpFront 流就在事件洗牌处错位，整局的遭遇、精英、首领、先古之民顺序表都会变（读码）；缺遗物 / 卡牌 / 药水纪元则遗物袋、奖励、商店乃至战斗内生成的牌都会变。即使纪元全齐，还要同时满足：每幕 3 个首领都见过（否则正式模式替换首领）、`NumberOfRuns > 0`、所有已解锁的替代幕都已发现（否则正式模式强制选它），全解锁开局才与玩家开局一致（读码）。

**外壳开局时要从玩家存档读入的状态**，分两种用法：

1. **规划一局已经在正式游戏里开始的跑局（推荐）**：直接读玩家的 `current_run.save`（`RunState.FromSerializable` + `SetUpSavedSingleplayer`）。存档里已有每个玩家的 `UnlockState`、幕列表、各幕房间表、全部随机数流、遗物袋，开局相关的差别（R4、C2、3.2 表的前 9 行）全部自动消失。还要从 `progress.save` 读入进程级的 `WongoPoints`（以及只影响文本的胜场、访问次数）；按摸底文档，`SaveManager.Progress` 也要随快照存取。
2. **离线自己开新局再去正式游戏照走**：从 `progress.save` 构造 `UnlockState`（`Epochs` 里状态为 Revealed 的 ID、`EncounterStats` 中属于遭遇的键、`NumberOfRuns`），并把 `Progress.DiscoveredActs` 设成玩家值；选幕（R4）与 `GenerateRooms` 里的发现顺序（C2）执行期间关 TestMode。这条路要复刻的东西更多、出错面更大；更省事的做法是让玩家先在正式游戏里用该种子开局，再按用法 1 读它的第一份自动存档。

---

## 4. 离线与正式游戏的差别清单（按风险排序）

工作量是粗估（一人日）。「确认」列：读码 / 推断 / 需实跑。

| 序 | 差别 | 改规则 / 随机数？ | 确认 | 建议处理 | 工作量 |
|---|---|---|---|---|---|
| D1 | 开局用 `UnlockState.all`，不读玩家进度：事件表、先古之民、遗物袋、卡池、药水池、Neow 有无全部可能不同（3.2） | 是，整局 | 读码 | 规划已开始的跑局时只从玩家 `current_run.save` 恢复（3.3 用法 1）；新开局按用法 2 构造 `UnlockState` | 0.5~1（读档恢复已在摸底里跑通，补读真实存档文件与 `progress.save` 字段） |
| D2 | 选幕不按 `DiscoveredActs` 强制（R4）；不做首领发现顺序替换（C2）；首局教学（C3、问号必事件等） | 是，开局 | 读码 | 同 D1；新开局时这几处执行期间关 TestMode 并注入玩家进度 | 0.5 |
| D3 | 三选一卡包永远选第一包（C1，`ScrollBoxes`） | 改内容（选择被固定），不改随机数 | 读码 | 照 AlphaDefect 做假卡包界面 + 关 TestMode，变成决策点 | 0.5 |
| D4 | 界面才执行的约束：`NeowsBones` 奖励不许跳过（U4）、选牌器路径恒可不选（U9）、`ShouldProceedToNextMapPoint`（U5，当前无实现） | 离线可能走出非法路线 | 读码 | 外壳在决策点按 `DisallowSkipping`、`canSkip`、`Cancelable` 限制可选动作；`Hook.ShouldProceedToNextMapPoint` 为假时禁止投票 | 0.5~1 |
| D5 | 战斗内执行方式：`NonInteractiveMode` 下动作同步执行、暂停为空操作；`RollingBoulderPower` 一次性结算（C6） | 可能改战斗结果与战斗流计数 | 推断 / 需实跑 | 先做正式游戏对照（下方 V1、V3）。差别属实再分别处理：滚石改成逐个结算；调度差别若存在，影响面是整个战斗内核的「真值」口径，要单独立项 | 验证 0.5~1；修复视结果 |
| D6 | 动作空间缺口：领奖顺序、丢药水再领、卡牌奖励备选项（跳过 / 重抽 / 钩子加的）、「打开后跳过」与「不打开」、休息处多选、宝箱跳过遗物、可取消选牌、Crystal Sphere / FakeMerchant / 污秽药水扔商人 | 不改随机数；离线少了正式游戏能走的路线（其中「打开后跳过」会改之后的卡牌奖励内容） | 读码 | 外壳的决策点模型补齐这些动作（多数可照搬 AlphaDefect `RunSession`、`FakeScreens`、`HeadlessFixes`） | 2~4 |
| D7 | 奖励生成相对 `ActionExecutor.Unpause`、`CombatEnded` 提前（U1） | 推断不改 | 推断 | 可改为在 `CombatEnded` 之后、像正式游戏一样延后到下一次泵时再发奖励，成本很低，顺手消除疑点 | 0.2 |
| D8 | 进度级随机内容：`WongoPoints` 决定是否多给徽章遗物 | 改内容（一件无效果遗物） | 读码 | 从 `progress.save` 读入并随快照存取 | 0.1 |
| D9 | 死亡不走 `OnEnded`（C7） | 不改规则 | 读码 | 外壳自己判死亡、结束搜索 | 0.1 |
| D10 | 存档内容差别：地图点历史不写金币 / 生命（S9）、离开商店前快照会丢历史（摸底 3.2）、`NumReloads`、`discovered_*` | 不改规则 | 读码 | 若要拿离线存档与正式存档逐字比，对这些字段做剔除或补写 | 0.2 |
| D11 | 文本格式化错误在 TestMode 下抛异常（S11） | 不改规则，可能中断 | 推断 | 外壳捕获后记录；必要时把 `SmartFormat` 也打成桩 | 0.1 |

### 最小验证办法（本轮都没有跑）

- **V1 正式游戏轨迹对照（覆盖 D5、D7 及整体）**：写一个只读日志模组，在正式游戏里每次 `EnterMapPointInternal` 结束、每场战斗结束、每个奖励组生成后，记录 12 条跑局级 + 4 条玩家级随机数流计数、遭遇、奖励内容、货架与价格、战斗结束时的生命 / 金币。用全解锁存档（或已读入的同一份存档）在正式游戏里按离线轨迹的选择走 6~10 个房间，与离线 `trace.jsonl` 逐条比较。
- **V2 解锁状态的离线 A/B（覆盖 D1，不用开游戏）**：同一种子各开一局：`UnlockState.all` 对「从一份真实 `progress.save` 只读副本构造的 `UnlockState`」，比较存档里的 `acts[i].rooms`、遗物袋、第一场战斗奖励。预期不同；用来量化差别范围。
- **V3 滚石（覆盖 C6）**：正式游戏里打出「滚石」后在 2 个以上敌人的战斗中记录每回合开始的伤害结算顺序与结果，与离线同一状态对照。
- **V4 选幕 / 首领替换（覆盖 D2）**：离线把 `Progress.DiscoveredActs` 设为缺一个替代幕、`UnlockState` 缺一个首领遭遇，关 TestMode 调 `GetRandomList` 与 `GenerateRooms`，确认幕与首领被替换。读码已足够确定，这一步只用于给外壳写回归测试。

### 最要紧的 5 条

1. **D1 开局解锁状态**：全解锁与真实玩家不一致时整局的房间表、遗物袋、卡池全错。解法明确：从玩家当前跑局存档恢复。
2. **D2 正式模式才有的开局分支**（未发现幕强制、首领发现顺序替换）：新开局时会选错幕或首领。
3. **D5 战斗内执行方式**：TestMode 下的同步调度与滚石的一次性结算，是否与正式游戏逐步一致没有实测；这条若有差别，影响的是整个战斗内核与回放的真值口径。
4. **D4 界面才执行的约束**：离线可能规划出正式游戏走不出的路线（不许跳过的奖励、不可跳过的三选一）。
5. **D3 三选一卡包固定选第一包**：静默猎手等开局拿卷轴箱时，离线永远替玩家做了同一个选择。

---

## 5. 没读到或没把握的地方

- **没有任何一项在正式游戏里实测过**。上游对拍器验证的是 Rust 内核与 TestMode 下的 C#，不是与正式游戏；本审计列的「等价」都是读码判断。
- **最没把握的判断**：`NonInteractiveMode` 下 `ActionExecutor` 同步执行与正式模式事件驱动执行，在有「不被等待的任务」（`TaskHelper.RunSafely`）时，随机数消耗次序是否完全相同（D5）；以及奖励生成相对 `Unpause` / `CombatEnded` 提前是否真的无影响（D7）。读码只查了直接订阅者，没有穷举所有钩子发出的并发任务。
- 界面层 263 处只按「`Create` / `ShowScreen` 返回 null、动画、音效」抽查分类，没有逐行读完；第 2 节的主流程节点（奖励、宝箱、商店、休息、事件、地图）是逐个读的，主流程以外的界面节点（图鉴、设置、联机界面等）没有读。
- AlphaDefect 的 `ui-to-logic-calls.txt`（v0.111.0，471 行，界面层调用的全部逻辑层方法）没有逐行对到 v0.114.0；第 2 节是从主流程出发读的，可能漏掉主流程之外由界面触发的规则动作（例如药水局外使用 / 丢弃、地图绘制以外的顶栏操作）。
- 战斗内的界面依赖（`LordsParasol` 调 `NMapScreen`、事件里的 `NGame`/`NDebugAudioManager`、`Trial` 的 `NEventRoom.Layout`）只沿用摸底文档 7.11 的记录，没有在 v0.114.0 重新普查「逻辑层不判空访问界面单例」的全部位置。
- `RollingBoulderPower` 正式模式的命中顺序由特效节点决定，没有读 `NRollingBoulderVfx` 的命中次序，无法断言正式游戏按哪种顺序结算。
- 进度状态的读取只普查了 `SaveManager.Instance.Progress` / `SeenFtue` / `IsRelicSeen` 等直接调用，没有追踪经由其他单例间接读取进度的路径。
- Blitz、每日挑战、自定义局、联机、Dread 模式不在本审计范围；文中凡涉及这些模式的分支都只标了「不在标准单人路径上」。
