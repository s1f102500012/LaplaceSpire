# 整局外壳可行性摸底：离线宿主走局外流程与房间边界存取（2026-12-01）

分支 `tools/laplace-host-spike`。问题：离线加载真游戏 `sts2.dll` 的 C# 宿主，能不能在战斗之外也把一局（v0.114.0、进阶 10）往前推，并在房间边界存取整局状态、从同一保存点分叉。背景见 `LAPLACE-READINESS-AUDIT-2026-12-01.md` 第 5 节与 `LAPLACE-INTERFACE-DECISIONS-2026-12-01.md` 第 1、2 节。

代码在 `tools/laplace-host-spike/`（摸底代码，不是正式实现）。没有改 `tools/lockstep-host/`、任何 `sts2-*` Rust 包、`upstream/`。标注约定同前：「实测」是本轮运行的输出；「读码」是读反编译源码确认的；「推断」是没有验证的判断。所有运行都有负载（机器上另有任务，`uptime` 负载 4~6）。

## 1. 结论

| 问题 | 结论 |
|---|---|
| A 最小贯通 | **通**。三个角色（铁甲战士 / 静默猎手 / 故障机器人）各从固定种子开局，先古之民 → 地图 → 战斗（抓根、Rust 求解、回放）→ 原版战后结算与奖励 → 下一房间，一路打过第一幕首领；铁甲战士继续换幕、在第二幕又走了 10 个房间。普通战、精英、首领、事件、问号房、商店、休息、宝箱、换幕全部能过（实测）。 |
| B 房间边界存取 | **通，但官方存档单独不够，要补三样**。官方 `RunManager.ToSave` → JSON → `RunState.FromSerializable` 恢复后，同样的选择走 6 个房间，逐项轨迹（遭遇、奖励牌、商店货架、事件、12 条跑局级与 4 条玩家级随机数流计数、战斗开局整份状态的哈希）**完全相同**（实测）。但整份存档逐字比较有三处不同：地图点 `CanBeModified` 往返丢失（官方存档的缺口）、存档外的 action / hook / choice / reward 编号、进程级的进度状态。三样补上之后，恢复后的整份存档与快照逐字相同，后续 6 个房间每个房间结束时的整份存档也逐字相同（实测，两个角色）。 |
| C 分叉 | **通**。同一保存点走两条不同的分叉（改地图选择 + 改奖励牌），再回头走原分叉，与原来逐字相同；同一进程连续恢复 20 次，20 次都与快照逐字相同，之后再走仍逐字相同；托管内存在 42~50 MB 之间来回、不增长，工作集 150~190 MB 平稳（实测）。找到一处会串的进程级状态（进度状态），已随快照存取。 |
| D 成本 | 局外每步约 4~10 ms（下限是摸底用的静默判定，约 4 ms）；快照保存 0.2~0.3 ms（首次 90~100 ms 含 JIT），恢复 3~5 ms（中位 4.5~4.8 ms），快照约 50 KB；回放里真游戏执行每场中位 10~13 ms（最多约 75 ms），加上每步起 `sts2 step-host` 子进程后中位 190~540 ms；`sts2 bench` 求解一场中位 40~620 ms、最长 5.6 s（首领）。都是有负载下的量级。 |
| E 全知读取 | **可以靠「保存 → 往前试走 → 读 → 恢复」得到，代价低**（恢复约 5 ms）。开局就定死、可直接读的：三幕地图（种子派生，但会被遗物改）、每幕普通战 / 精英 / 首领 / 事件 / 先古之民的顺序表。依赖随机数流计数的：卡牌奖励（玩家级 Rewards 流 + 稀有度保底）、商店货架（玩家级 Shops 流 + 遗物袋）、问号房类型（跑局级 UnknownMapPoint 流 + 概率状态）。实测：同一场战斗用两档求解打（14 步 / 8 步、终局生命 62 / 60），战后奖励与 Rewards 流计数完全相同，说明「下一场的奖励」不取决于怎么打，只取决于进场前的状态。 |

## 2. A：逐步记录

运行：`run.sh a-walk --walk --rooms 26 --seed LAPLACE1 --character IRONCLAD`（另两次为静默猎手 `LAPLACE2`、故障机器人 `LAPLACE3`，`--rooms 16`），进阶 10。宿主照对拍器的做法启动：`GameBootstrap.EnsureBootstrapped`（纯内存存档、TestMode、Godot 绕过），所有异步续延在 `MainLoopContext` 上同步泵。

### 2.1 每一步怎么驱动

| 步骤 | 调的真游戏入口 | 本宿主补的东西 |
|---|---|---|
| 开局 | 照 `StartRunLobby.BeginRunLocally` 选幕：`new Rng(StringHelper.GetDeterministicHashCode(seed), "act_selection")` → `ActModel.GetRandomList`；`Player.CreateForNewRun(…, UnlockState.all)` → `RunState.CreateForNewRun` → `RunManager.SetUpNewSingleplayer(state, shouldSave:false)`（内部 `InitializeNewRun` + `GenerateRooms`）→ `FinalizeStartingRelics` → `Launch` → `EnterAct(0, doTransition:false)` | 无。`EnterAct(0)` 在 `StartedWithNeow` 为真时直接 `EnterMapCoord(起点)`，进先古之民事件房 |
| 先古之民 / 事件 | `EventSynchronizer.GetLocalEvent().CurrentOptions`；非「继续」选项走 `EventSynchronizer.ChooseLocalOption(k)`，「继续」选项直接 `EventOption.Chosen()`（同 `NEventRoom.OptionButtonClicked`）；`IsFinished` 后视为可以离开 | 事件里的选牌走测试选牌器（`CardSelectorStack.SetTestSelector`，策略：取前 max(min,1) 张）；事件给的奖励组走 `RewardsSet.testSelector`（见奖励一行） |
| 地图 | 可走点同 AlphaDefect `RunSessionMap.Travelable`（`MapTravel.GetTravelablePointsFrom`）；`ActionQueueSynchronizer.RequestEnqueue(new VoteForMapCoordAction(me, state.MapLocation, new MapVote{coord, mapGenerationCount}))` → `MapSelectionSynchronizer` → `RunManager.EnterMapCoord` | 泵到 `CurrentRoom` 换了且 `IsChangingRooms` 为假。选哪一格：摸底用的路线规划（往后看 8 行，尽早遇到问号房、商店、休息、精英、宝箱），B/C 按「第 n 次地图决策」覆盖 |
| 进战 | `EnterMapPointInternal` 建 `CombatRoom`，原版自己开战、跑开战钩子 | 泵到第 1 回合可操作（条件同 `RealCombatDriver.RunRealCombatAction` 的安全边界）。开战钩子里的选牌走测试选牌器（取前几张），不交给求解器 |
| 抓状态 | 对拍器 `TryCaptureJson`（`InCombatLiveStateCapturer.Capture` + `CaptureHostMetadata` + `CaptureSupplement`），再补 `actIndex/mapCol/mapRow` | 无 |
| 求解 | 子进程 `sts2 bench root.json --policy prod.json --boss-policy prod-boss.json --dop 1`（生产策略，不限时、按节点上限，可复现），取 `roots[0].actions` | 进程内按根状态 JSON 的哈希缓存路线（根逐字相同 ⇒ 路线相同），B/C 里重复的战斗不重复求解 |
| 回放 | 对拍器 `RouteReplay` 的映射：`RunRustRouteStep`（每步 `sts2 step-host` 取 R_k 与选择窗口）→ `MapRouteAction` → 压 `RouteCardSelector` → `RealCombatDriver.RunRealCombatAction` | 去掉逐步 `diff-state` 比较；结束后不 `CleanupActiveRun`（对拍器每条路线都清掉整局）。代码以 `partial class RustLockstepFuzzer` 写在本目录，直接用对拍器的私有工具 |
| 战后结算 | 原版 `CombatManager.EndCombatInternal` 全段（`AfterCombatEnd`、`AfterCombatVictory`、`SaveRun(room)`、`UpdateProgressAfterCombatWon`、`CombatWon` 事件） | `CombatWon` 的订阅者在正式游戏里是界面节点 `NCombatUi.OnCombatWon`。照 AlphaDefect `UiFlows` 补上它的逻辑部分：`room.OfferRoomEndRewards()`（不给奖励的遭遇走 `ProceedFromTerminalRewardsScreenAsync`） |
| 奖励 | `RewardsSet.Offer` 在 TestMode 下调 `RewardsSet.testSelector`；逐个 `RewardsSetSynchronizer.SelectLocalReward(reward)`（与点奖励按钮等价）；卡牌奖励内部经 `CardSelectorStack.GetSelector(player).GetSelectedCardReward` 选牌 | testSelector **先挂起**（存下奖励组、等一个 TaskCompletionSource），等回放结束、`RouteCardSelector` 出栈后，驱动再放行、按策略领：金币、有空槽的药水、遗物、卡牌奖励拿第 0 张（可覆盖）。战斗奖励组领完后照 `NRewardsScreen` 的「继续」：普通房 `ProceedFromTerminalRewardsScreenAsync`，首领房 `ActChangeSynchronizer.SetLocalPlayerReady()`（同 AlphaDefect `AfterChoice`）；非终结的奖励组没领完时 `SkipLocalRewardsSet` |
| 回到地图 | 原版 `Proceed()` 只开地图界面（无头下是空操作），当前房间仍是打完的 `CombatRoom` | 无。下一步直接投票 |
| 休息处 | `RestSiteSynchronizer.GetLocalOptions()` / `ChooseLocalOption(k)`（返回 `Task<bool>`） | 策略：生命低于 70% 休息，否则锻造（升级选牌走测试选牌器） |
| 商店 | `MerchantSynchronizer.GetLocalInventory()`（进店时 `OnMerchantEntered` 生成货架）；`MerchantEntry.OnTryPurchaseUnsynchronized(inv)` | 进店时不许删牌就 `CardRemovalEntry.SetUsed()`（同 `NMerchantCardRemoval`）。策略：买一张买得起的最便宜的牌 |
| 宝箱 | `TreasureRoom.DoNormalRewards()` → `DoExtraRewardsIfNeeded()`；`TreasureRoomRelicSynchronizer.PickRelicLocally(0)` → `ProceedFromTerminalRewardsScreenAsync` | 照 AlphaDefect `UiFlows.OnRelicsAwarded` 订阅 `RelicsAwarded`、按结果发遗物（`NTreasureRoomRelicCollection` 的逻辑部分）。同步器每局重建，订阅要在每次建局 / 恢复后重挂 |
| 换幕 | `ActChangeSynchronizer.SetLocalPlayerReady()` → `EnterNextAct` → `EnterAct(1)`（第二幕起进 `MapRoom`，先古之民在地图上的 Ancient 点） | 无 |

两处必须补的绕过（不补就段错误 139）：

1. **`MegaInput` 的静态构造**：卡牌奖励生成备选项时 `CardRewardAlternative` 的构造函数读 `MegaInput.cancel` 等静态字段，`MegaInput` 的静态构造造 `Godot.StringName`，打到 Godot 原生层（实测：第一场战斗胜利、发奖励时崩）。照 AlphaDefect `GodotShim`：`StringName(string)` / `NodePath(string)` 构造置空（空 StringName 转 string 得空串，不走原生）。
2. **原生调用陷阱**（同样借自 AlphaDefect `GodotShim.InstallNativeGuard`）：把 GodotSharp 的原生回调表整张填成一个托管陷阱，误调原生接口时打印托管调用栈、以退出码 97 退出。没有它，段错误时托管栈全丢，只能靠打点二分。装上之后所有后续运行没有再触发（实测）。

保真补丁（借自 AlphaDefect `FidelityPatches`，执行期间临时关 TestMode 走正式分支）：`Cauldron.GenerateRewards`、`CallingBell.GenerateRewards`、`MerchantRoom.Exit`、`MerchantPotionEntry.CalcCost`（少了它商店药水价格不抽随机数，之后所有商店与原版同种子不一致）。`CardSelectCmd.FromChooseABundleScreen` **没有**打（正式分支要弹选包界面，本摸底没有接管它的假界面），TestMode 下永远选第一包。

### 2.2 各房间类型通过情况（实测，三个角色合计）

| 房间类型 | 次数 | 情况 | 怎么过 |
|---|---|---|---|
| 先古之民（开局） | 3 | 能过 | 选第一个未锁选项（GOLDEN_PEARL ×2、SCROLL_BOXES ×1） |
| 先古之民（第二幕 Ancient 点） | 1 | 能过 | 同上（TEZCATARA） |
| 普通战 / 弱怪 | 24（含问号房里的 3 场；第二幕 6 场） | 全部能过，全部胜 | 抓根 → bench → 回放到胜利，回放状态全部 `completed`，0 次映射失败 |
| 精英 | 8（第二幕 1 场） | 全部能过，全部胜 | 同上 |
| 首领（第一幕） | 3 | 全部能过，全部胜（THE_KIN、SOUL_FYSH、LAGAVULIN_MATRIARCH） | 同上；领奖后换幕 |
| 问号房 | 9 | 能过（5 次事件、3 次战斗、1 次宝箱） | 进房后按实际房型处理 |
| 事件（问号房里） | 5 次，4 种（MORPHIC_GROVE、ROOM_FULL_OF_CHEESE ×2、SUNKEN_TREASURY、BRAIN_LEECH） | 能过 | 选第一个未锁选项；选项内的选牌（2 张 / 2 张）走测试选牌器 |
| 商店 | 4 | 能过 | 3 次买到牌（24~26 金币），1 次没钱 |
| 休息处 | 8 | 能过 | 休息 5 次、锻造 3 次 |
| 宝箱 | 5（含问号房里的 1 次） | 能过 | 拿第一件遗物 |
| 换幕 | 1 | 能过 | 首领奖励后 `SetLocalPlayerReady` |

三次运行游戏日志 `[ERROR]` 都是 0 行。战斗回放终局生命比 Rust 自称多的部分是战后结算（铁甲战士燃烧之血 +6），与 `REPLAY-IN-GAME` 文档的口径一致。

## 3. B、C：做法与实测

### 3.1 快照与恢复（`RunSnapshot.cs`）

- **保存**（在地图边界：当前房间处理完、奖励领完、还没投票）：
  - `RunManager.Instance.ToSave(null)` → `JsonSerializer.Serialize(…, JsonSerializationUtility.GetTypeInfo<SerializableRun>())`，约 50 KB。官方存档里已有：12 条跑局级随机数流（`SerializableRunRngSet`，种子 + 计数）、每个玩家的 4 条玩家级随机数流（`SerializablePlayer.Rng`）、概率状态（问号房、卡牌稀有度保底、药水）、遗物袋、每幕的房间顺序表与已访问计数、当前幕地图、访问过的地图点、地图点历史、已见事件。
  - 存档外另记：`ActionQueueSet.NextActionId`、`ActionQueueSynchronizer.NextHookId`、`PlayerChoiceSynchronizer.ChoiceIds`、`RewardsSetSynchronizer.GetNextRewardIds()`、地图上 `CanBeModified == false` 的点、`SaveManager.Instance.Progress` 的序列化。
- **恢复**：`RunManager.CleanUp(graceful:false)` → 恢复进度状态 → `RunState.FromSerializable(save)` → `SetUpSavedSingleplayer(state, save)` → `ShouldSave = false` → `Launch()` → 重挂订阅 → `GenerateMap()`（用存档里的地图）→ 改回 `CanBeModified` → 快进四个编号（同上游 `PlayerBeatReplayRunner` 的四个 `FastForward*`）→ `LoadIntoLatestMapCoord(new MapRoom())`。
  - 最后一步传一个 `MapRoom` 当「预完成房间」：`EnterMapPointInternal` 就不建新房、不追加地图历史，问号点也不再掷房型，玩家站回最后一格的地图上。传 `null` 会重进最后一格的房间（再打一遍那场战斗）。
- **指纹**：`ToSave(null)` 的 JSON，去掉存档时间、开始时间、运行时长、通关时间、重载次数，再加上四个编号、地图生成次数、进度状态的哈希。逐字比较，逐键给出差异路径。

### 3.2 B：L0（不经存取）对 L1（恢复后同样走法）

- 做法：开局走到第 N 场战斗打完、回到地图，存快照 S；L0 直接往下走 6 个房间；然后恢复 S，用同样的策略再走 6 个房间（L1）。
- 比较：
  - **轨迹**：每个房间的进房记录（候选格、选中格、房型、遭遇、事件、楼层、16 条随机数流计数）、事件选项、选牌、卡牌奖励的三张牌与备选项、奖励组内容与领取后的生命 / 金币 / 随机数流计数、商店货架与价格、休息结果、宝箱遗物，以及每场战斗开局整份 LiveStateJson 的哈希、路线步数、终局生命。
  - **指纹**：每个房间结束时的整份存档。

| 运行 | 快照位置 | 轨迹 | 每房间结束时的整份存档 | 恢复后存档与快照 |
|---|---|---|---|---|
| 铁甲战士 `LAPLACE1`（第 1 场战斗后，第 2 层） | 战斗房 | 20 条对 20 条，**全同** | 6 个房间**全同** | **逐字相同** |
| 静默猎手 `LAPLACE2`（第 2 场战斗后，第 3 层） | 战斗房 | 21 条对 21 条，**全同** | 6 个房间**全同** | **逐字相同** |
| 铁甲战士，三样补正全关（`--no-fix-can-modify --no-restore-progress --no-fast-forward-ids`） | 战斗房 | 20 条对 20 条，**全同** | 不同（见下） | 不同：10 处 `can_modify`、4 个编号、进度哈希 |
| 铁甲战士，快照点在商店里（第 3 个房间后，第 4 层） | 商店房 | 19 条对 19 条，**全同** | 不同：离开商店那一层的地图点历史少了 `card_choices` / `potion_choices` / `relic_choices` | 逐字相同 |

结论：

- 官方存档路径本身已经保住了所有影响后续局面的随机数流：两类随机数流的计数在保存和恢复后一致，后续逐房间的计数也一致（实测）。审计 5.3 说的「现在的恢复不恢复玩家级随机数流」是对拍器 `BundleRestorer` 的做法问题，`FromSerializable` 本身会恢复玩家级随机数流。
- 三处不同，各自的原因与影响：
  1. **地图点 `CanBeModified` 往返丢失**：`SerializableMapPoint.CanBeModified` 的初值是 true，序列化却用 `WhenWritingDefault`（读码），值为 false 的点不写进存档，读回来变成 true。真游戏读档也一样。会影响之后改地图的效果（`MapPathPruning`、`MapPointTypeCounts` 只挑 `CanBeModified` 的点，推断：改地图的遗物 / 事件）。补正：另记这些点，恢复后改回 false。
  2. **四个同步编号不在存档里**：不补时 `nextActionId` 从 17 退回 0，`choiceIds` 与 `rewardIds` 清零（实测）。6 个房间里没有影响任何局面，只有指纹不同（实测）。推断：这些编号只用于联机同步与回放对齐。照上游做法快进，成本为零。
  3. **进程级进度状态会串线**：「首次见到」的卡牌、药水、遗物、敌人由 `SaveManager.Progress`（离线时只在内存里）判断，判为首次时才写进玩家存档的 `discovered_*` 列表（`ProgressSaveManager.MarkPotionAsSeen` 等，读码）。L0 先见过 GAMBLERS_BREW，L1 再见时就不算首次，L1 的 `discovered_potions` / `discovered_enemies` 少了一项（实测）。只影响图鉴 / 统计字段，不影响战斗与局外随机数（推断）。补正：进度状态随快照一起存取。
- **快照点要放在「离开房间之后」**：在商店里存快照，恢复后当前房间是 `MapRoom`，离开时不再执行 `MerchantRoom.Exit`，那一层地图点历史就少了未购商品的记录（实测）。其他房间的 `Exit` 也有副作用（读码）：
  - `EventRoom.Exit`：`EventSynchronizer.BeforeExitingRoom` 与每个事件的 `EnsureCleanup`；
  - `RestSiteRoom.Exit`：`BeforeLocalRestSiteExited` / `AfterAllRestSitesCompleted`；
  - `TreasureRoom.Exit`：`OnRoomExited`。
  - 战斗房后存快照没有问题（`CombatRoom.Exit` 只清战斗对象，实测逐字相同）。正式实现应把快照点放在官方自动存档的位置，见第 7、8 节。

### 3.3 C：分叉与连续恢复

铁甲战士 `LAPLACE1`，快照在第 1 场战斗后：

- **分叉 b**：恢复 S，第 1 次地图决策改选另一格（Monster 而不是问号房），第 1 个卡牌奖励改拿第 2 张。轨迹从第 1 条起就不同（进了 FUZZY_WURM_CRAWLER_WEAK，L0 进的是 MORPHIC_GROVE 事件），符合预期。
- **b 之后再走 a**：恢复 S，用原策略再走 6 个房间。与 L0 轨迹 20 条全同，6 个房间结束时的整份存档全同（实测）。静默猎手的同样测试也全同（那次第一个地图决策只有一格可走，分叉只改了卡牌奖励）。
- **连续恢复 20 次**：每次恢复后做一次快照保存和指纹。20 次指纹全部与快照逐字相同。之后再走 6 个房间，与 L0 轨迹全同、整份存档全同（实测，两个角色）。

| 第几次恢复 | 1 | 5 | 10 | 15 | 20 |
|---|---|---|---|---|---|
| 托管内存（强制全量 GC 后，铁甲战士） | 43.1 MB | 46.3 MB | 43.0 MB | 47.1 MB | 42.8 MB |
| 工作集（铁甲战士） | 186.9 MB | 185.5 MB | 182.4 MB | 182.4 MB | 182.3 MB |
| 托管内存（静默猎手） | 46.2 MB | 49.6 MB | 43.5 MB | 47.7 MB | 43.5 MB |

没有看到累积。被检查过、没有串线的进程级对象：
- `RunManager.Instance` 与 `CombatManager.Instance`（单例复用，每次 `CleanUp` 重建同步器）；
- `CardSelectorStack` 的静态测试选牌器、`RewardsSet.testSelector`（本宿主全程持有）；
- 对拍器 / 模组侧的抓取器静态状态（同一场战斗在 L0、L1、20 次恢复后抓出来的根状态哈希逐字相同）。

唯一串线的是 3.2 第 3 条的进度状态。

## 4. 可能写盘的路径与处理

第一次运行前读码列出，之后每次运行都经 `run.sh` 比对（存档目录约 5300 项、游戏三个 mods 目录 503 项、CombatSolver / Sentry 用户目录 74 项）。

| 路径（读码） | 什么时候触发 | 处理 |
|---|---|---|
| `SaveManager.SaveRun` → `RunSaveManager.SaveRun`（`EnterMapPointInternal` 自动存档、`EndCombatInternal` 的 `SaveRun(room)`、`EventRoom` 的 `SaveRun(this)`） | 每进一个房间、每场战斗胜利、部分事件 | 先看 `RunManager.ShouldSave`：新开局传 false；`SetUpSavedSingleplayer` 会设成 true，恢复后立刻改回 false。即使为 true，写入的也是 `MemorySaveStore`（`SaveManager.MockInstanceForTesting`，纯内存字典） |
| `SaveManager.IncrementNumReloads` | `SetUpSavedSingleplayer` | TestMode 下直接返回（只把存档对象的 NumReloads 加 1，所以指纹去掉这个字段） |
| `SaveManager.SaveProgressFile` → `ProgressSaveManager.SaveProgress` | 每场战斗胜利 | `GameBootstrap` 已打补丁跳过；即使执行也写内存存档 |
| `UpdateProgressAfterCombatWon`、`MarkCardAsSeen` 等进度更新 | 战斗胜利、见到新内容 | 只改内存里的 `ProgressState`（见 3.2 第 3 条） |
| `RunManager.OnEnded` → `UpdateProgressWithRunData` / `SaveRunHistory` / `DeleteCurrentRun` | 整局结束（死亡、胜利、放弃） | 受 `ShouldSave` 控制，且都走内存存档。本轮没有触发（没有死亡） |
| `RunManager.WriteReplay`、`CombatReplayWriter` | 战斗结束 | `WriteReplay` 已打补丁跳过；`CombatReplayWriter.IsEnabled = !TestMode`，为假 |
| Godot 文件接口（`GodotFileIo`、`FileAccessStream`、`LocManager`、`AtlasManager`、`ReleaseInfoManager`） | 真存档层、资源 | 本宿主不用 `GodotFileIo`（`SaveManager.ConstructDefault` 不调）；`FileAccess.Open` / `DirAccess.Open` 打补丁返回 null；进程里没有 Godot 原生库，原生调用现在会进陷阱（退出码 97），物理上写不了 |
| `sts2.dll` 里直接用 System.IO 写的地方（`AutoSlayLog`、`ScenarioLog`、开发者控制台日志打包、`ViewportCapture`、`FileDropHandler`、`NMultiplayerTest`、`NPatchNotesScreen`、三个账号 / 档案迁移器） | 自动测试、开发者控制台、启动迁移 | 都不在局内流程上；迁移表不注册，`InitProfileId` 不调 |
| Sentry（`SentryService.CaptureException` 在存档失败等处调用） | 出错时 | `SentryGodotInitializer` 自己打印「not loaded … skipping」，`SentryService.IsEnabled` 为假，调用是空操作 |
| 成就（`AchievementsHelper`）、平台在线状态（`UpdateRichPresence`） | 胜利、首领、进幕 | v0.114.0 里 `AchievementsHelper` 的方法体为空；`UpdateRichPresence` 在 TestMode 下返回 |
| 排行榜 `NullLeaderboardStrategy`（字段初始化构造 `GodotFileIo(账号目录)`） | 每日挑战结束 | 不在流程上；真触发会进原生陷阱 |
| CombatSolver 模组 | 抓取器日志、设置文件 | 日志写到输出目录 `logs/`（`InitReplayModLogger`）；不初始化 `ModRuntime`，不读写设置文件 |
| 本宿主自己的输出 | 每次运行 | 只写 `target/laplace-spike/<标签>/`（summary.json、trace.jsonl、work/、snapshot.save.json、logs/）；`sts2` 子进程只写 `-o` 指定的文件 |

**实测**：本轮共 20 次宿主运行（含调试期间 6 次段错误退出），每次运行前 `pgrep -x SlayTheSpire2` 都没有游戏进程，运行后三个目录的清单全部无差异。

## 5. 成本的量级（实测，有负载）

| 项目 | 中位 | 范围 | 说明 |
|---|---|---|---|
| 宿主启动（Harmony 绕过 + ModelDb） | — | 0.66~0.94 s | 每进程一次 |
| 开局（建局 + 进先古之民） | — | 75~134 ms | 含首次 JIT |
| 地图投票 + 进房间 | 4~5 ms | 2.7~39 ms | 下限约 4 ms 来自静默判定（连续 4 次空泵、每次最多等 1 ms），真实执行更短 |
| 事件选项 | 4~7 ms | 4~12 ms | 同上 |
| 休息处 / 商店购买 / 宝箱 | 4~5 / 4~5 / 8~10 ms | — | 同上 |
| 快照保存（ToSave + JSON + 编号 + 进度） | 0.2~0.3 ms | 首次 90~100 ms | 首次含 JIT；快照约 50 KB |
| 快照恢复 | 4.5~4.8 ms | 3.2~29 ms | 含 `CleanUp`、`FromSerializable`、`GenerateMap`、进 `MapRoom` 与静默判定 |
| 指纹（ToSave + JSON 规范化） | 0.3~0.4 ms | — | |
| 抓根 | 约 1 ms | 首次 35~47 ms | |
| 求解（`sts2 bench` 子进程，生产策略，单线程） | 40~620 ms | 14 ms~5.6 s | 第一幕普通战几十毫秒，精英 / 首领 1~6 s |
| 回放：真游戏执行部分 | 10~13 ms / 场 | 2.5~75 ms | 正式实现的回放成本应接近这个量级 |
| 回放：含每步 `sts2 step-host` 子进程 | 190~540 ms / 场 | 120 ms~1.5 s | 每步一次子进程（重放根 + 全部前缀），换成常驻句柄后基本消失 |
| 一整局第一幕（17 个房间） | — | 5.6~16 s 墙钟 | 大头是求解与 `step-host` 子进程；局外部分合计不到 0.3 s |

## 6. E：全知读取（只调查）

结论：整局规划器想要的三类「未来信息」都可以用「保存 → 往前试走一步 → 读结果 → 恢复」精确得到。B/C 已实测这条路逐字准确，恢复约 5 ms，局外一步约 5 ms。差别在于有的信息开局就定、可以直接从存档里读，有的取决于流计数，只能在当时的状态上试走或复算。

| 信息 | 由什么决定（读码） | 能否直接读 |
|---|---|---|
| 三幕地图 | `StandardActMap.CreateFor` 用 `new Rng(runState.Rng.Seed, $"act_{n}_map")`，只取决于种子；但进幕时才生成，会被 `Hook.ModifyGeneratedMap` / `ModifyGeneratedMapLate` 改（遗物、`replaceTreasureWithElites`） | 当前幕：存档里有；后两幕：用种子复算可得「未被改过的」地图，被改的部分要等进幕 |
| 每幕的普通战 / 精英 / 首领 / 事件 / 先古之民顺序 | 开局时 `RunManager.GenerateRooms` 用 UpFront 流一次抽好，存进各幕的 `RoomSet`（存档 `acts[i].rooms`）；取用时按已访问计数取下一个 | **开局就定，直接读**。下一场普通战 = `normalEncounters[normalEncountersVisited]`。事件要过 `EnsureNextEventIsValid`（按当时状态跳过不允许的事件）与 `Hook.ModifyNextEvent`，「下一个事件是谁」取决于进房时的状态 |
| 问号房的房型 | 进房时 `RunOddsSet.UnknownMapPoint.Roll(blacklist, state)`，用跑局级 UnknownMapPoint 流 + 概率状态；黑名单取决于上一格的房型和下一行的点型 | 依赖流计数与路径：只在问号房消耗，所以「从现在起下一个问号房」的结果由当前计数 + 走哪条路决定，试走可得 |
| 事件的真实结果 | `EventModel.Rng = new Rng(种子 + 玩家槽位 + hash(事件 ID))`，每个事件每次从计数 0 开始；部分事件另用玩家级 Rewards / NonCombatGeneration 流 | 事件自带的随机部分开局就定（同一事件同样选择结果相同）；用玩家级流的部分依赖计数，试走可得 |
| 战斗奖励牌 | `CardFactory.CreateForReward` 用玩家级 Rewards 流 + `PlayerOdds.CardRarity` 保底；金币数（`GoldReward`）、药水掉落（`PotionReward`）、遗物稀有度（`RelicFactory.RollRarity`）也用同一条 Rewards 流；另有若干事件和遗物（DustyTome、PaelsTooth、ScrollBoxes、WingCharm 等）消耗它 | 依赖流计数。战斗内部不消耗 Rewards 流（读码：战斗内生成用跑局级 Combat* 流）。**实测**：同一场战斗用生产档与弱档各打一次（路线 14 步 / 8 步、终局生命 62 / 60），奖励组（金币 14、药水 GAMBLERS_BREW、牌 IRON_WAVE / SWORD_BOOMERANG / BODY_SLAM）与之后的 Rewards 计数（24）完全相同。所以「下一场的奖励」在进场前就定了，只要中间不经过别的消耗 Rewards 流的事 |
| 商店货架 | 进店时生成（`MerchantSynchronizer.OnMerchantEntered`）：牌用玩家级 Shops 流（稀有度 `RollWithoutChangingFutureOdds`，不改保底）；遗物从遗物袋**尾部**取（`PullNextRelicFromBack`），精英 / 宝箱从头部取；药水价格也抽 Shops 流（要有保真补丁） | 依赖 Shops 计数（只有商店消耗）、遗物袋和持有遗物。从现在到下一个商店之间不买东西、不改遗物袋尾部，货架就不变；试走可得 |

做法建议：
- 规划器在每个地图决策点存一次快照。对每个候选格试走进房，读遭遇、事件、货架、问号房结果，再恢复；每个候选一次往返约 10 ms。
- 战斗奖励要等战斗结束才生成，但与怎么打无关（实测），所以试探奖励时可以用最便宜的方式结束战斗（例如 AlphaDefect 的 `resolve`：`CreatureCmd.Kill` 全部敌人 + `CheckWinCondition`）。这种结束方式本身是否改变奖励（金币比例 `CalculateGoldProportion` 取决于战斗）**没有验证**。

## 7. 已知边界与坑（交接清单）

1. **段错误首先查静态构造与 StringName**。界面类的静态字段（`MegaInput` 等）造 `Godot.StringName`，打到原生层就段错误，托管栈全丢。正式外壳一开始就装原生调用陷阱（退出码 97 + 托管栈）和 `StringName` / `NodePath` 构造置空。这两段借自 AlphaDefect `GodotShim`，见 `BorrowedAlphaDefect.cs`。
2. **奖励必须挂起处理**。最后一个回放动作执行到战斗胜利时，`CombatWon` → `OfferRoomEndRewards` → `RewardsSet.Offer` 是在 `RouteCardSelector` 还压在选牌器栈上的时候同步跑起来的。如果在 testSelector 里当场领卡牌奖励，就会调到 `RouteCardSelector.GetSelectedCardReward`，它会抛「战斗中出现了卡牌奖励选择」。做法：testSelector 先 await 一个闸门，回放结束后由驱动放行。
3. **`CombatWon` 没有订阅者就不会发奖励**。正式游戏里由界面 `NCombatUi.OnCombatWon` 订阅。外壳要自己订阅，并照原样区分「给奖励」和「`ProceedFromTerminalRewardsScreenAsync`」。首领奖励领完后不是 `Proceed`，而是 `ActChangeSynchronizer.SetLocalPlayerReady()`；双首领时第一只打完先进第二只。
4. **同步器每局重建**。`SetUpNewSingleplayer`、`SetUpSavedSingleplayer` 都会新建 `TreasureRoomRelicSynchronizer` 等对象，订阅（`RelicsAwarded`）要在每次建局、恢复后重挂。
5. **不要用 `RealCombatDriver.CleanupActiveRun` 做恢复前的清理**。它会把 `CardSelectorStack._testSelector` 置空，外壳的局外选牌器就没了。直接用 `RunManager.CleanUp(graceful:false)`。
6. **`SetUpSavedSingleplayer` 会把 `ShouldSave` 设成 true**。恢复后要改回 false（与新开局一致；写的虽然是内存存档，但会多做序列化）。
7. **恢复要用 `LoadIntoLatestMapCoord(new MapRoom())`**。传 `null` 会重进最后一格的房间（重打那场战斗、重掷问号房）。
8. **官方存档的三个缺口**（3.2）：`CanBeModified`、四个同步编号、进程级进度状态。少补任何一样，逐字比较都过不了；其中 `CanBeModified` 可能影响之后改地图的效果。
9. **快照点要在离开房间之后**（3.2 最后一条）。商店、事件、休息、宝箱的 `Exit` 都有副作用，在房间里存快照、站回 `MapRoom` 恢复会丢掉它们。正式实现应在「旧房已退出、新房未建」的点取快照：
   - 正好是官方自动存档的位置：`EnterMapPointInternal` 里 `ExitCurrentRooms` 之后、`SaveRun(null)` 处；
   - 可以挂在 `RunSaveManager.SaveRun` 上，或把 `ShouldSave` 打开、读 `MemorySaveStore` 里的 `current_run.save`。
   - 注意这时 `VisitedMapCoords` 已经加进了新坐标。要做成分叉点，需要把「选哪一格」留到恢复时再给，见第 8 节。
10. **TestMode 会改变内容的分支**：
    - AlphaDefect 列的 5 处里本摸底打了 4 处，`FromChooseABundleScreen`（三选一卡包）仍是 TestMode 行为（永远选第一包）；静默猎手开局选的 SCROLL_BOXES 可能走到这里，没有核对。
    - 这张表是 AlphaDefect 在 v0.113 上审计的，没有在 v0.114.0 上重新列全部 `TestMode.IsOn` 分支。正式实现前要重新审计（AlphaDefect 有 `audit-testmode` 的做法：IL 扫描所有读 `TestMode.IsOn` 的方法）。
11. **界面单例不判空的逻辑**。AlphaDefect 记录了若干处逻辑层不带 `?.` 访问界面单例的地方，本轮都没有遇到：
    - `LordsParasol` 调 `NMapScreen.Instance.SetTravelEnabled`；
    - 事件里调 `NGame.Instance.ScreenShakeTrauma`、`NDebugAudioManager.Instance.Play`（DenseVegetation、JungleMazeAdventure 等）；
    - `Trial` 调 `NEventRoom.Instance.Layout`；
    - 凯撒蟹首领的背景。
    - 遇到时会以退出码 97 停在原生陷阱，带托管栈。AlphaDefect 的做法是给这些单例造未初始化的假对象，再用 `UiCallStubber` 把界面方法置空。
12. **需要假界面的事件**：Crystal Sphere（`NCrystalSphereScreen` 驱动小游戏）、FakeMerchant（买卖全在 `NFakeMerchant` 节点里）、三选一卡包正式分支。AlphaDefect `FakeScreens` / `HeadlessFixes` 有现成做法，本摸底没有接。
13. **静默判定有约 4 ms 的地板**（连续 4 次空泵）。游戏逻辑里少数 `Task.Delay` 是真实时间等待（AlphaDefect 记录 Amalgamator 事件 300 ms），续延会晚到，静默判定可能提前返回。AlphaDefect 的 `DelayPatch` 在主线程上把 `Task.Delay` 改成立即完成。本轮没有遇到，没有接。
14. **开战期间的选择**（开战遗物挑牌等）走局外选牌器，不交给求解器（同审计 5.3 第 4 条）。
15. **求解必须可复现才能缓存路线**：`--dop 1`、`timeBudgetMs 0`、按节点上限。限时或多线程时，同一个根可能给出不同路线，B/C 的「轨迹全同」就要改成按路线比较。
16. **回放成本的大头是每步一次 `step-host` 子进程**（重放根 + 全部前缀，O(n²)）。正式实现走常驻句柄后，可按步推进 Rust 状态，同时拿到选择窗口。
17. **对拍器的私有工具是用 `partial class` 借来的**（`RunRustRouteStep`、`MapRouteAction`、`RouteCardSelector`、`TryCaptureJson`、`CallStep`、`Exec`、`InitReplayModLogger`）。另一个任务正在改 `tools/lockstep-host/`，签名一变本目录就编译不过。见第 8 节。
18. **死亡与整局结束没有走过**（三个角色都没死）。`RunManager.OnEnded`、`IsGameOver` 后的处理、`RewardsSet.Offer` 在玩家已死时直接返回，这些分支都没有实测。
19. 地图投票后泵到 `CurrentRoom` 换了为止，30 s 超时。地图被重新生成时（Golden Compass 类），`MapGenerationCount` 要用最新的值，本轮没有遇到。

## 8. 正式实现的建议

**从 AlphaDefect 借（MIT，注明出处）**：
- `GodotShim` 里的原生陷阱、`StringName` / `NodePath` 置空，以及它对 `GD` / `OS` / `Engine` / 主循环 / 帧耗时的托管桩（与上游 `GameBootstrap` 重叠的部分择一）；
- `GameShim` 的界面单例假对象与 `UiCallStubber`（第 7 节第 11 条）；
- `FidelityPatches` 加上它的 `audit-testmode` 审计做法，在 v0.114.0 重新审计；
- `FakeScreens`（卡牌奖励、卡包、Crystal Sphere）、`HeadlessFixes`（可取消的选牌、FurCoat 判空、污秽药水扔商人）；
- `UiFlows`（已借）、`RunSession` 的各房间决策枚举（事件选项、休息、商店的失败重试与删牌、宝箱、药水丢弃与使用）；
- `DelayPatch`（若外壳改用 AlphaDefect 的 `Pump` 泵）；
- `MapGenPatch`（地图生成提速，结果与原实现逐字相同；本轮开局 75~134 ms，未必需要）。
- 它的 `Branch.cs` 做的是「公平重设」（把看不到的未来换掉，给局外分枝打局用），不是精确存取；整局规划器若要「不偷看」的对照分支，可以参考。

**复用对拍器 / 上游宿主**：
- `GameBootstrap` + `MemorySaveStore` + `MainLoopContext`（已验证够用）；
- `TryCaptureJson` 与 `CaptureSupplement`（抓取）；
- `RouteReplay` 的映射逻辑：动作映射、选牌窗口、身份键（`PickMapping`）；
- `RealCombatDriver.RunRealCombatAction`（安全边界的判定）；
- `run.sh` 的比对做法。

**对拍器需要的改动**（本轮没有改，记在这里）：
1. 把 `RouteReplay.cs` 里的 `RunRustRouteStep` / `MapRouteAction` / `RouteCardSelector` / `MatchRustWindow` 与 `RustLockstepFuzzer` 里的 `TryCaptureJson` / `MergeHostMetadata` / `CallStep` / `Exec` 拆成一个 `internal` 的独立类（例如 `RouteExecutor`），不依赖 `RustLockstepFuzzer.Options` / `Stats`。外壳与对拍器共用，不再靠 `partial`。
2. 回放执行与「恢复对局包 / 每条路线结束 `CleanupActiveRun`」解耦：`ReplayOne` 现在把恢复、回放、比较、清理写在一个方法里。
3. 上游 `RealCombatDriver.WaitForPlayableOrEnded` 是私有的，外壳只能抄一份。最好在对拍器侧提供一个公开的「泵到第 1 回合可操作」。
4. `RealCombatDriver.CleanupActiveRun` 会清掉静态测试选牌器。对拍器自己用没问题，外壳不能用（第 7 节第 5 条）。
5. 回放的 Rust 侧改走常驻句柄（接口约定第 1 节），去掉每步子进程；选择窗口也从句柄的 NeedsChoice 直接拿。

**外壳的形态建议**：
- 决策点驱动：同 AlphaDefect `RunSession.GetDecision` / `Choose`，把奖励、选牌、事件、休息、商店都做成挂起的决策点，策略由 Python 侧或规划器给。
- 战斗：抓根 → 进程内求解 → 回放 → 原版战后结算。
- 快照放在官方自动存档的位置：「旧房已退出、新房未建」，`VisitedMapCoords` 已追加之前。实现可以是一个 Harmony 钩子，挂在 `EnterMapPointInternal` 里 `ExitCurrentRooms` 之后；或者把 `EnterMapCoord` 拆成「退出 + 存快照」和「进新格」两步自己调。恢复后用「进哪一格」作参数调 `EnterMapCoord(coord)`。

**工作量估计**（对照审计 5.4 的 a~d）：

| 块 | 内容 | 估计 |
|---|---|---|
| a 持续一局的驱动 | 本摸底已证明可行；正式化要补决策点模型、错误与卡住检测、死亡 / 胜利 / 换幕与双首领、第三幕 | 中（3~5 天） |
| b 回放执行加发散重解 | 抽出 `RouteExecutor`，接常驻句柄，发散时从当前状态重新抓根求解 | 中（2~4 天，依赖常驻句柄） |
| c 存取与分叉 | 快照点前移到官方自动存档位置 + 三项补正 + 回归测试（逐字比较） | 小～中（1~2 天） |
| d 局外 API 全覆盖 | 全部事件（含假界面三类）、药水局外使用与丢弃、删牌 / 变牌 / 附魔选牌、可取消选牌、TestMode 分支重审、界面单例假对象 | 大（1~2 周，大头是事件覆盖与审计；可大量照搬 AlphaDefect） |

## 9. 没验证的东西

- 死亡、整局胜利、放弃等整局结束分支（`OnEnded`、`IsGameOver` 后）。
- 第二幕首领、第三幕、双首领（进阶 10 的 DoubleBoss）。
- 三选一卡包正式分支、Crystal Sphere、FakeMerchant、事件中开战（`ShouldResumeParentEventAfterCombat`，`ProceedFromTerminalRewardsScreenAsync` 的 `ResumePreviousRoom` 分支）。
- 卡牌奖励的跳过 / 重抽备选项（代码有「跳过」的写法，没跑到）、药水栏满时的药水奖励、局外使用 / 丢弃药水、商店删牌、买遗物 / 药水。
- 普通事件只见过 4 种、先古之民 2 种，选项一律选第一个；其余几十种事件都没有走过。
- 快照点在事件房、休息处、宝箱之后的存取：只测了战斗房之后（逐字相同）和商店里（丢了 `MerchantRoom.Exit` 的历史）；其余按读码推断会丢 `Exit` 副作用。
- 同步编号对局面「没有影响」只在 6 个房间里观察到，没有逐个读码确认它们的全部用途。
- `CanBeModified` 丢失对改地图效果的实际影响（只读码推断）。
- 进阶 10 以外、静默猎手 / 故障机器人 / 铁甲战士以外的角色（储君、死灵缚者）。
- 用「强制结束战斗」试探奖励是否与正常打完一致（第 6 节）。
- 连续恢复只做了 20~25 次。数千次、多线程或同进程多局并存都没有测。
- 用的 `target/release/sts2` 是本工作副本已有的二进制（ABI 1、支持 v0.114.0），没有在本分支重新构建（本分支没有改 Rust）。

## 复现

```bash
dotnet build tools/laplace-host-spike/LaplaceHostSpike.csproj -c Release
# A1：只开局（第一次运行用）
tools/laplace-host-spike/run.sh a1-start --probe-start --seed LAPLACE1 --character IRONCLAD --ascension 10 --out $PWD/target/laplace-spike/a1-start
# A：一路走 26 个房间（含第一幕首领与换幕）
tools/laplace-host-spike/run.sh a-walk --walk --rooms 26 --seed LAPLACE1 --character IRONCLAD --ascension 10 --sts2 $PWD/target/release/sts2 --repo $PWD --out $PWD/target/laplace-spike/a-walk
# B/C/D/E：第 1 场战斗后存快照，往后走 6 个房间，连续恢复 20 次
tools/laplace-host-spike/run.sh bc-ironclad --branch --snap-after-combats 1 --continue-rooms 6 --restores 20 --seed LAPLACE1 --character IRONCLAD --ascension 10 --sts2 $PWD/target/release/sts2 --repo $PWD --out $PWD/target/laplace-spike/bc-ironclad
# 官方存档单独往返（三项补正全关）、快照点放在商店里
tools/laplace-host-spike/run.sh bc-raw --branch ... --no-fix-can-modify --no-restore-progress --no-fast-forward-ids
tools/laplace-host-spike/run.sh bc-after-shop --branch --snap-after-rooms 3 ...
```

产物：`target/laplace-spike/<标签>/summary.json`（各项结论与计时）、`trace.jsonl`（逐条轨迹）、`work/fight-NNN/`（每场的根状态与求解结果）。排查用的环境变量：`LAPLACE_TRACE=1` 逐步打点，`LAPLACE_TRACE_TYPES=类型全名前缀,...` 给这些类型的所有方法加打点前缀。
