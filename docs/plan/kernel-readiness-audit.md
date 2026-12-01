# 作为整局系统「战斗内脏」的就绪度审计（2026-12-01）

背景：上层系统打算把局内战斗交给本内核与求解器（完美信息求解），局外由建在 `tools/lockstep-host/` 上的薄 C# 外壳在离线真游戏程序集上跑，再往上是 Python 的局外模型与整局规划器（每场战斗下发资源定价、进程内高频调用、战后把结果精确写回真游戏整局状态）。本文逐项看现状离这个目标差什么。

**做法与限制**：只读代码、文档与 `git log`，**没有编译，也没有跑求解、测试、对拍或批跑**（机器上另有回归在跑）。所有行号对应主线 `938ebbc`。标注约定：

- 「读码确认」：读了源码对应行。
- 「文档」：引自仓库现有文档里的实测或读码结论，本次没有重做。
- 「推断」：没有验证的判断。

文中不摘录原版或上游源码，只给路径与方法名。

---

## 0. 总览

| # | 项 | 结论 | 缺口大小 |
|---|---|---|---|
| 1 | 随机生成与状态进战的完整性 | **基本就绪**。随机生成、发现、变牌、生成药水都按导入的随机数流确定地执行；发现类停下来作待选项，由搜索展开。缺口在接口约定：抓取器漏写若干遗物私有键（南瓜蜡烛会让战斗结果变错）、导入遇到不认识的 ID 整体失败、`allowRandomCards` 名不副实 | 小～中 |
| 2 | 跨战持久状态的数据出口 | **有缺口**。内核停在判出胜负的那一刻，从不执行原版的 `AfterCombatEnd` / `AfterCombatVictory`。终局状态可以完整导出，但成长计数、战斗中生成药水的标记、偷窃的未追回额、额外奖励都导不出 | 中（走「真游戏回放」时为小） |
| 3 | 跨战资源定价是否集中、可外部注入 | **有缺口**。药水逐种覆盖、成长单价、遗物计数目标已经能按请求下发；生命缩放、最大生命权重、补给抵扣、终局首领规则、复活惩罚、战后回血表都是写死的常量；金币没有定价。同一常量在节点分和终选里各写一份 | 中 |
| 4 | 多线程确定性与进程内调用形态 | **有缺口**。C ABI 可用，资源池复用对结果中性。但并行度大于 1 时不可复现（另一任务在修），宿主入口 `host_v1` 强制限时，每次调用都要做 JSON 编解码。没有 PyO3 绑定，也没有常驻状态句柄 | 中 |
| 5 | `tools/lockstep-host/` 的可复用性 | **底座可用、外壳缺失**。离线托管、恢复原局、抓状态、把路线放回真游戏回放都已经有了，回放还被实测证明与内核逐根一致。缺的是：出战交接（写回整局状态）、房间边界快照与分叉、驱动局外流程的入口，而且每场开头都会清掉整局 | 大 |

**最要紧的五个缺口**（按对上层系统的伤害排序）：

1. **战后结算不在内核里**（第 2 节）。燃烧之血类回血、MadScience 升级、PumpkinCandle 减场、额外奖励、偷窃追回都不执行，其中一部分不追踪也不导出。建议不要「把内核终局状态写回 RunState」，而是**把求解路线放回真游戏回放**，让原版自己走完战后结算（第 5.4 节）。
2. **抓取器与内核的遗物私有键对不上**（第 1.5 节）。PumpkinCandle 会让拿到后前 5 场每回合少 1 能量，局外模型会因此错误地低估这件遗物。BoneTea、Girya 等键也不写；局外外壳要由真游戏开战，这些键在开战类效果上同样要补。
3. **定价分散、写死**（第 3 节）。局外模型想下发的「每点终局生命权重 / 每槽药水成本 / +1 最大生命 / +1 金币」里，只有药水（按种类）和成长牌单价能注入；金币没有定价项；生命缩放与最大生命权重在节点分和终选里各写一份。
4. **宿主入口强制限时、并行不可复现**（第 4 节）。训练要求逐字可复现，只能走通用入口、`timeBudgetMs: 0`、`maxDegreeOfParallelism: 1`，把并发放到「多场战斗同时求解」这一层。
5. **外壳缺出战交接与房间边界分叉**（第 5.3 节）。现有工具每场都 `RunManager.CleanUp`，没有任何 `RunState` 序列化或写回代码。

---

## 1. 随机生成与状态进战的完整性

### 1.1 现状

**卡池与药水池**

- 静态卡池由生成代码给出：`sts2-types/src/generated_ids.rs:8919-9564`，共 9 个池（6 个角色、无色、诅咒、状态）。每池张数与原版 `CardPools/*CardPool.cs` 相同（读码确认，只比了张数，没有逐张比成员）。
- 运行时优先用快照带来的池：`RootStaticContext` 里有 `card_generation_pools`、`transformation_pools`、`potion_generation_pool` 等字段（`sts2-kernel/src/snapshot.rs:1065-1075`）；只有字段为空时才退回静态池（`sts2-kernel/src/commands/card_factory.rs:156-227`）。上游抓取器会写这些池。所以从真游戏进战时，「已解锁哪些牌」以真游戏为准（读码确认）。
- 变牌池按「战斗中 × Blitz × 是否允许特殊稀有度」预建，见 `card_factory.rs:22-107`（读码确认）。
- 药水共享池 45 种，与原版 SharedPotionPool 相同；每个角色池 3 种（`sts2-content/src/potions/mod.rs:262`、`:310-342`）。稀有度阈值、战斗中排除的 3 种药水与原版 `PotionFactory` 一致（`mod.rs:767-773`）（读码确认）。
  - 差异 1：快照不带 `unlockedPotions` 时，角色药水不检查纪元是否解锁。
  - 差异 2：某个稀有度没有候选时，内核退回从整池抽（`mod.rs:813-816`）。
  - 两处在从真游戏进战时都基本不会触发（推断）。

**执行时怎样处理随机效果**（全部读码确认）

| 类别 | 处理 | 代表与位置 |
|---|---|---|
| 随机生成一张牌 | 按调用方指定的 `run_rngs` 流确定地生成 | `card_factory::get_for_combat`（`card_factory.rs:428-505`）；Stoke（`sts2-content/src/cards/ironclad.rs:1222-1240`） |
| 发现（多选一） | 先按 `CombatCardGeneration` 流抽出候选，再停下返回 `NeedsChoice`；choice_queue 里有预填答案就直接用 | Discovery（`sts2-content/src/cards/colorless_special.rs:892-922`，续行 `:2867`）；Attack / Skill / Power / Colorless 药水同一模式（`potions/mod.rs:660-700`） |
| 变牌 | 随机目标按流确定；需要先选牌的停下等选择 | `card::transform_to_random`（`sts2-kernel/src/commands/card.rs:388-403`）；EntropyPower（`sts2-content/src/powers/batch_a_m.rs:2760-2786`） |
| 生成药水 | 按流确定。Alchemize 用 `CombatPotionGeneration`；EntropicBrew 用战斗外池加 `NonCombatGeneration` | `potions/mod.rs:819-835` |
| 真正不支持 | 返回 `KernelError::unsupported`，只剩少数嵌套情形 | 见 1.3 |

**搜索时怎样处理**

- 随机数流是 `BattleState` 的一部分。搜索克隆状态往下推，每个分支只看到导入的流决定的那**一个**结果，不取期望、不采样（推断，依据：`card_factory.rs:459,498` 直接推进 `run_rngs`；搜索层没有机会节点或采样代码）。
- 换句话说，求解器**知道未来的随机结果**，这与「完美信息求解」的设定一致。`docs/fidelity/replay-in-game.md` 在 61 根、181 条路线上实测真游戏结局与内核自称逐根一致（文档），说明从真游戏恢复后，随机数流是对得上的。
- 发现等多选一由搜索展开成分支：深度不超过 4，候选多时先筛选（`sts2-search/src/coordinator.rs:3135-3150`，读码确认）。
- **`allowRandomCards` 名不副实**（读码确认）：
  - 整个搜索层只有 `coordinator.rs:1704` 一处读它，作用是关掉时**跳过 11 种 `uses_rng` 药水**（AttackPotion、BottledPotential、DistilledChaos、EntropicBrew、SneckoOil 等，`potions/mod.rs:45-107`）。**不排除任何牌。**
  - 各入口取值不同：宿主入口写死 `true`（`sts2-ffi/src/host_wire.rs:799`）；`SearchPolicy::default()` 是 `false`（`sts2-search/src/lib.rs:400`）；sts2-cli 的 solve / bench 用默认值（`policy-lab/policies/prod.json` 显式写 `true`）。
  - 另外，生成表 `POTION_META_TABLE` 里 `uses_rng` 全是 false（`sts2-types/src/generated_ids.rs:7989`）。真正生效的是 content 那份（读码确认）。

### 1.2 已满足

- 卡池和药水池齐全，在从真游戏进战时以快照为准。
- 四类随机效果都确定地执行，没有「跳过」或「近似」分支。
- 停在待选项上的状态可以导出导入（`pendingContinuation`，`d5e039c`，`docs/fidelity/fork-fixes-round6.md` §1.6）。
- 真游戏回放全部一致（文档）。
- 遗物：战斗内有效果的 193 件里，188 件与真游戏比对一致（`docs/fidelity/relic-coverage.md:10-17`，文档）。

### 1.3 缺口（按严重程度）

1. **抓取器漏写遗物私有键，内核读的键名也对不上**（`docs/known-issues.md:141-150`，文档）。
   - PumpkinCandle：内核读 `<KindleCount>k__BackingField`，原版字段是 `_kindleCount`，抓取器两边都不写。结果是拿到后前 5 场每回合少 1 能量，**会改变战斗结果**。
   - 同类：BoneTea、EmberTea、TeaOfDiscourtesy 的 `_combatsLeft`，`Girya._timesLifted`，`FurCoat._actIndex` / `_markedCoordinates`，`PenNib._doubleDamageCard`，以及 FishingRod、ToyBox 等战斗外计数。
   - 影响：局外模型会错误地低估南瓜蜡烛这类遗物，或在开战类效果上算错。
2. **导入遇到不认识的 ID 整体失败**（读码确认）。
   - 不认识的遗物 `snapshot.rs:1278-1279`、牌和药水 `:1062-1075`、能力 `:1406`、怪物 `:1366`、附魔 `:1162`，都直接 `unsupported`，整次求解失败。
   - 局外外壳需要定义失败时的回退（例如交给 C# 求解器，或把这场标成「内核不可解」），否则局外模型会把「求解失败」当成「这条构筑坏」。恢复语料里模组遗物变成 DEPRECATED 就属于这一类（`docs/eval/restored-corpus.md`，文档）。
3. **静默丢失**（读码确认）。
   - 不认识的 JSON 键：DTO 没有 `deny_unknown_fields`。
   - 不认识的随机流名：`snapshot.rs:1058-1068` 用 `if let Some` 跳过。
   - `combat_generated_potion_mask` 导入时置 0（`snapshot.rs:1507`）：中途进战时，战斗中生成的药水会按付费药计价。
   - 成长计数 `growth_rewards`、`prior_*` 折叠历史不进 DTO。
   - `Daily` 导入为 `Standard`。
   - `removed_from_state` 的牌导出时被过滤，柄号重编。
   - 248 个字段的统计：保真 175、重算 41、丢失 23、改变 9（`docs/fidelity/snapshot-fidelity.md:175-250`，文档）。
   - 对「从开战第 1 回合进战」的外壳，中途字段大多是缺省值，影响小；对「房间中途分叉」影响大（推断）。
4. **嵌套选择仍不支持**（读码确认）。
   - Bombardment 在钩子里自动打出时遇到选择（`sts2-content/src/cards/regent.rs:1811`）。
   - 「从抽牌堆顶逐张打出并升级」时洗牌留下待选项（`colorless_special.rs:455`）。
   - 默认的 `AfterAutoPostPlayPowerResume`（`sts2-kernel/src/content_dispatch.rs:709`）。
   - 抽牌里的洗牌选择不当场等待，属近似（`known-issues.md:111-117`）。
   - 这些很少出现，但出现时整场求解报错。
5. **`allowRandomCards` 语义误导**：名字像是控制「随机出牌」，实际只控制 11 种药水；关掉时局外模型会以为某些药水无用（读码确认）。
6. 转译对拍不一致的 5 张（BulletTime、Wish、Cleanse、AdaptiveStrike、Stoke），以及遗物未覆盖的 4 件（GamblingChip、Toolbox、ChoicesParadox、FurCoat）。
   - 这两份清单的参照分别是转译代码和真游戏，不等于内核有错，但属于没有被真游戏证明的部分（`docs/fidelity/transpile-all-cards.md:21-40`、`fidelity/relic-coverage` 文档）。
   - 15 张 AnyAlly 多人牌单人局打不出，属正常。

### 1.4 改法与工作量

| 改动 | 工作量 | 会改变现有搜索结果吗 |
|---|---|---|
| 抓取器补遗物私有键，内核键名同步改成原版字段名（两边一起改） | 小 | 会，只影响持有这些遗物的根，属于修正 |
| 导入失败按类别返回结构化错误码（缺哪类 ID、ID 是什么），外壳据此回退 | 小 | 不会 |
| 把 `growthRewards`、`combatGeneratedPotionMask` 加进 DTO（可选字段） | 小 | 不会；中途进战时会，属修正 |
| `allowRandomCards` 改名或拆分成 `allowRngPotions`，旧名保留为别名 | 小 | 不会 |
| 嵌套选择补续行点 | 中 | 只影响原来报错的局面 |

---

## 2. 跨战持久状态的数据出口

### 2.1 现状

**内核在哪里停下**

- 胜负判定在 `sts2-kernel/src/engine.rs:24-42`（`check_win_condition`），只置 `is_in_progress=false` 和 `won`；返回值是 `StepOutcome::CombatEnded{won}`（`continuation.rs:145-149`）（读码确认）。
- **`hooks::after_combat_victory`（`hooks.rs:2351`）和 `after_combat_end`（`hooks.rs:2364`）在非测试代码里没有任何调用**（读码确认，`rg` 全仓）。
- 所以内核停在原版 `CombatManager.EndCombatInternal` 之前，没有执行以下任何一步：复活、`Hook.AfterCombatEnd`、`CombatRoom.OnCombatEnded`（金币比例与奖励）、`Player.AfterCombatEnd`、`Hook.AfterCombatVictory`（推断，按原版 `CombatManager.cs` 的顺序比对）。

**现有出口**（读码确认）

- 单步接口 `sts2_rs_step_oracle`：结束时返回 `outcome="CombatEnded"`、`won`，再加完整的 `LiveStateJson` 和随机数流（`sts2-ffi/src/lib.rs:228-237`）。其中：
  - `PlayerDto` 里有 `currentHp`、`maxHp`、`gold`、`deckHandles`、`potionSlots`、`cumulativeHpLost`（`snapshot.rs:159-187`）；
  - 每张牌带 `privateFields`、`floorAddedToDeck`；
  - 遗物带 `privateFields`；
  - 顶层有 `goldWasStolen`。
- 宿主求解接口 `HostResultDto`（`host_wire.rs:277`）。
  - 终局快照 `HostTerminalSnapshotDto` 有 `playerHp`、`playerMaxHp`、`postCombatRelicHeal`（估算值）和 `outstandingStolenResource`。**最后这项被写死为 0**（`host_wire.rs:1436`）。
  - 用药记录在 `potionUses`。
- 通用求解接口返回 `InCombatSolution`：动作序列加统计（`sts2-search/src/lib.rs:504-540`）。**不含终局状态**，要拿终局状态得用单步接口把动作回放一遍。
- CLI 的 `FinalOutcome` / `MetricV2`（`sts2-cli/src/outcome.rs:47-115`）是评测口径，不是数据出口。

### 2.2 跨战副作用 × 内核是否追踪 × 是否可导出

原版位置只给文件与方法名；内核位置为读码确认，另有标注的除外。

| 跨战副作用 | 原版结算点 | 内核是否追踪 | 是否可导出 |
|---|---|---|---|
| 终局生命 / 最大生命（含 Feed 加最大生命） | 战斗内 | 是（`state.rs:1310-1311`；Feed 在 `ironclad.rs:879`） | 是：`PlayerDto`；宿主接口有 `playerHp` / `playerMaxHp` |
| 金币（战斗内加减，如 HandOfGreed） | 战斗内 `PlayerCmd.GainGold` | 是（`commands/gold.rs:14,21`；`colorless_special.rs:1249`） | 是：`player.gold` |
| 牌组牌的私有数值成长（GeneticAlgorithm、TheScythe、附魔 Goopy） | 战斗内，经 `DeckVersion` 改牌组那张牌 | 是（`defect.rs:876-886` 改牌组柄） | 是：`cards[].privateFields`，按 `deckHandles` 找 |
| 战斗中从牌组移除（盗贼 Swipe / ThievingHopper） | 战斗内 | 是（`act2.rs:1881-1885`） | 是：`deckHandles` 变化 |
| 盗贼死后把牌还回牌组 | 战斗内，SwipePower 死亡时 | **否**（`batch_n_z.rs:6424-6429` 是空操作） | 否 |
| 战斗中变化进牌组 | 战斗内 | 是（`card.rs:361-370`） | 是 |
| MadScience 战斗结束时升级牌组牌（ImprovementPower） | **战斗结束时** `AfterCombatEnd` | 写了，但跑不到（`batch_a_m.rs:3981`） | 否 |
| 成长计数 `GrowthCounters`（10 类） | — | 是（`state.rs:1855-1866`） | **否**（不在 DTO 里，`snapshot.rs` 里搜不到 growth） |
| 遗物跨战计数（PenNib、Nunchaku、IronClub、TuningFork、GalacticDust 等） | 战斗内累积 | 是 | 是：`relics[].privateFields` |
| 遗物战斗结束时才改的计数（PumpkinCandle 减 1、HappyFlower 类重置状态） | **战斗结束时** `AfterCombatEnd` | 否 | 否 |
| 药水栏各槽位终局（用掉、新获得、FairyInABottle 自动触发） | 战斗内 | 是（`state.rs:1330`） | 是：`potionSlots`；宿主接口有 `potionUses` |
| 「战斗中生成」的药水标记 | — | 是（`state.rs:1331`） | **否**，导入时置 0（`snapshot.rs:1507`） |
| 被偷的金币 / 偷回的奖励（Heist、GremlinMerc） | 战斗内记 GoldStolen；敌人死时加奖励；`CombatRoom` 按比例削金币掉落 | 部分：只记 `gold_was_stolen`（`batch_n_z.rs:6324`），未追回额在搜索里现算（`sts2-search/src/eval.rs:2593-2625`）；HeistPower 是空操作（`batch_a_m.rs:3612`） | 只导出 `goldWasStolen`；未追回额恒为 0 |
| 额外奖励（Royalties、ForbiddenGrimoire、TheHunt 调 `AddExtraReward`） | 战斗内或战斗结束时，进 `CombatRoom.ExtraRewards` | 只记成长计数（`regent.rs:1473`、`silent.rs:1073`）；ForbiddenGrimoirePower 是空操作（`batch_a_m.rs:3162`） | 否 |
| 燃烧之血 / 黑血 / MeatOnTheBone 战后回血 | **战斗结束时** `AfterCombatVictory`（`AfterCombatVictoryEarly`） | 不执行；只按写死的 6 / 12 / 12（≤50%）估算（`eval.rs:654-700`） | 只有估算值 `postCombatRelicHeal` |
| 金币掉落比例与奖励生成 | **战后** `CombatRoom.OnCombatEnded`、`RewardsSet` | 否 | 否 |

**原版战斗内与战后的边界**（读码确认，`CombatManager.EndCombatInternal` 的顺序）：

```
复活 → Hook.AfterCombatEnd → CombatRoom.OnCombatEnded（金币比例、OfferRoomEndRewards）
     → Player.AfterCombatEnd → Hook.AfterCombatVictory → 存档 / RunModel.OnCombatFinished
```

- 从「复活」到 `AfterCombatVictory` 都在战斗管理器里同步执行，不在奖励界面。燃烧之血回血、MadScience 升级、PumpkinCandle 减场都属于这一段。
- 真正的战后流程（奖励界面、`ModifyRewards`、`AfterRewardTaken`）从 `RewardsSet.Offer` 开始。

如果要**把内核终局状态写回 RunState，再由原版走战后流程**，就必须先在 RunState 上补执行 `AfterCombatEnd` / `AfterCombatVictory` 这一段，而原版这一段依赖战斗内对象（能力、生物），写回之后已经不存在（推断）。这正是第 5.4 节推荐「真游戏回放」的原因。

### 2.3 已满足

- 终局的生命、最大生命、金币、牌组（含私有数值）、药水栏、遗物私有字段，都能从单步接口的导出状态里完整拿到。
- `fidelity/replay-in-game` 实测：战斗结束时这些量与真游戏逐根一致（文档）。

### 2.4 缺口（按严重程度）

1. **战斗结束段（`AfterCombatEnd` / `AfterCombatVictory`）完全不执行**。上表有 5 类副作用依赖它：回血、MadScience、遗物减场或重置、ForbiddenGrimoire / Royalties 奖励、盗贼还牌。
2. **求解接口不返回终局状态**，只有动作序列；要拿终局状态得再走一遍单步接口。宿主接口的终局快照字段太少，偷窃字段还恒为 0。
3. **成长计数和生成药水标记导不出**。局外模型想知道「这一场 Feed 拿了几次」，只能对比开战与终局的最大生命去反推。
4. **偷窃、额外奖励没有结构化导出**：内核没有奖励列表这个概念。

### 2.5 改法与工作量

| 改法 | 内容 | 工作量 | 风险 |
|---|---|---|---|
| A（推荐） | 不在内核里补战后段。外壳把求解路线放回真游戏回放（`tools/lockstep-host/RouteReplay.cs` 已有），让原版自己执行 `EndCombatInternal` 全段和之后的奖励流程。内核只负责「选路线」 | 小～中，主要在外壳 | 不改搜索结果 |
| B | 内核加 `CombatSettlement` 导出：终局 DTO + 成长计数 + 生成药水掩码 + 未追回偷窃 + 「需要战后段处理」的遗物与能力清单，供外壳校验回放结果 | 小 | 不改搜索结果 |
| C（不推荐） | 在内核里接上 `after_combat_end` / `after_combat_victory`，补齐 Heist、ForbiddenGrimoire、Swipe 还牌、奖励列表 | 中～大，每件都要对照原版并对拍 | 会改变终局口径；接上回血会改变 `postCombatRelicHeal` 的估算路径。要保证终选不变，得把估算和真执行对齐 |

---

## 3. 跨战资源定价是否集中、可从外部注入

> 2026-12-01 更新：本节的收拢方案已实施（`ResourcePricing`，策略键 `pricing`），字段表、每个量现在的唯一出处与上界剪枝的处理见 [`reference/resource-pricing.md`](../reference/resource-pricing.md)；下面是实施前的读码现状。

### 3.1 现状：每种资源在哪里折成分数

| 资源 | 定义位置 | 能按请求覆盖吗 | 用在哪里 |
|---|---|---|---|
| 终局生命 | 缩放 `persistent_hp_scale`：幕末首领 35、终局首领 20、其他 100（`eval.rs:724-730`）。可用 `actTransitionBossHpStrategy` / `finalBossHpStrategy` = `MinimizeHpLoss` 取消缩放（`eval.rs:707-721`） | 只能二选一（缩放或不缩放），不能给任意权重 | 终选与节点分（胜利分支）都用 `compute_net_persistent_hp_delta_centi`（`eval.rs:743-783`）；快评基础分另写一份（`eval.rs:2850-2885`，`weights::HP` = 30000/点，`eval.rs:26`） |
| 节点分生命权重 | `EvalWeightSet` 表：Legacy 300/centi，Csharp 系列 390/420/300（`eval.rs:4122-4186`） | 能选一档（`evalWeightSet`），不能给数值 | 只用于节点分 |
| 药水成本（三档） | 9 / 14 / 18（`eval.rs:76-78`），按种类分档（`eval.rs:869-892`） | **能**：`potionHpThresholdOverrides` 按**种类**覆盖，夹在 0–100（`eval.rs:900-902`、`:913-915`） | 根上按栏冻结成 `root_slot_costs`，用于终选的机会成本和节点分 |
| 药水特殊规则 | 龙涎香 max(18, ⌈最大生命×40%⌉)、血药 max(9, 最大生命×20%+1)、药水形石头 0（`eval.rs:916-931`）；生成的药水 0 成本（`por.rs`，见 `search/metric-refine-potion` §1.1） | 被种类覆盖顶掉；「生成药水免费」不能改 | 同上 |
| 终局首领的药水 | 每瓶只计 0.5 点（`RUN_ENDING_POTION_TIE_BREAK_CENTI`，`eval.rs:82`、`:964-966`）；终局首领由 `room_type==Boss && act_index>=2 && !isNonFinalAct3Boss` 判定（`eval.rs:589-591`） | 只能用 `isNonFinalAct3Boss` 开关 | 终选与节点分 |
| 幕末首领的药水 | 生命按 35% 计、药水按全价计，等于药水相对贵约 2.9 倍（`search/metric-refine-potion` §1.1 文档） | 否 | — |
| 补给抵扣 | 掉落预测：写死 40% / 精英 +12.5%，白兽雕像与 Blitz 必掉（`eval.rs:577-630`）；炼制补回每次写死 9（`eval.rs:979-983`）；抵扣后下限 0.5（`REPLACED_POTION_FLOOR_CENTI`） | 部分：`potionRewardReplacementHpCredit` 在 `predictPotionReward` 打开时可以直接给值（`eval.rs:604-606`） | 只用于机会成本 |
| 最大生命增减 | +1 → 2 点、−1 → 1 点（`MAX_HP_GAIN_WEIGHT_CENTI` / `LOSS`，`eval.rs:80-81`）；终局首领不计，Feed 部分扣除（`eval.rs:763-773`）。**快评基础分里另有一份字面量 `2.0 * weights::HP`**（`eval.rs:2866-2874`） | 否；`ignoreLongTermRewards` 只能整体关掉增益 | 终选与节点分 |
| 金币 | **没有定价项**。只有偷窃：`theftPolicy=PreserveResources` 时，未追回偷窃和放跑偷金币的敌人在终选里按字典序排在 V 之前（`eval.rs:4673-4686`），节点分每点 −1e6（`eval.rs:73`） | 只能开关 | — |
| 成长牌 / 成长奖励 | `growthBudgets: GrowthCounters`，每类每次给多少点生命（`state.rs:1899-1911`、`eval.rs:2335-2339`、`:2824`） | **能**（宿主接口有 `HostGrowthBudgetsDto`） | 终选（并入长期生命差）、节点分 |
| 遗物计数目标 | `relicCounterRules`：每条规则一个 `hpAllowance`，只覆盖 11 种计数（`eval.rs:114-126`、`:213-221`、`:298-347`） | **能**，但范围限于这 11 种 | 终选与节点分 |
| 复活惩罚 | 回血量 × 9（`DEATH_SAVE_PREMIUM_PERCENT=900`，`eval.rs:84`、`:811-819`） | 否 | 终选与节点分 |
| 战后遗物回血 | 写死只认 BurningBlood 6、BlackBlood 12、MeatOnTheBone 12（`eval.rs:661-684`） | 否 | 终选（单调部分）、节点分 |
| 评测口径 | sts2-cli 的 v1 / v2（`sts2-cli/src/outcome.rs:8-9`、`:64-86`），自带一份 `POTION_HP_COST` 并重算内核函数 | — | 只用于评测，不进搜索 |

### 3.2 节点分与终选口径是否一致

- **终选**（真正的目标）是字典序 `cmp_eval_cand`（`eval.rs:4660-4720`），依次比较：
  1. 硬约束
  2. 胜
  3. 存活
  4. 没有事件判负
  5. 复活次数少
  6. （偷窃开关打开时）偷窃
  7. **V = 长期生命差 − 药水机会成本**
  8. 长期生命差
  9. 成长当量
  10. 后面还有若干平分规则
- **节点分的胜利分支**（`eval.rs:4316` 起）与终选**基本一致**：同一个 `compute_net_persistent_hp_delta_centi`，同一个药水净成本，乘 `victory_hp` 权重。另外加了几项终选里没有的量：`net_hp×2`、成长次数 ×5000、遗物优先级（读码确认）。
- **节点分的未胜分支**是启发式（敌血、来伤、铺垫、首领中途折算等），药价权重随 `EvalWeightSet` 变，推演里的药价修正也随之变（`eval.rs:4191-4198`）。
- **不一致点**（读码确认）：
  - 快评基础分 `evaluate_fast`（`eval.rs:2850-2885`）用的是固定的 `weights::HP` 和字面量 `2.0`，不随 `EvalWeightSet` 走，也没有接 `MAX_HP_GAIN_WEIGHT_CENTI`。
  - 外部改最大生命权重时，如果只改常量那一处，基础分和终选就会分叉。
  - 「首领中途全价生命」`bossMidCombatFullHp` 只改节点分，不改终选（`search/eval-single-point` §3，文档）。
  - 推断：任何外部定价都必须**同时**进终选、节点分（胜利分支和快评基础分）、推演药价，否则会出现「节点分偏好的路线终选不要」，浪费束宽。

### 3.3 缺口（按严重程度）

1. **金币没有定价项**。局外模型下发「+1 金币 = x 点生命」无处可放；HandOfGreed 这类收益只能经成长单价间接表达。
2. **生命权重不能给任意值**。只有三档缩放（100/35/20）加上 `MinimizeHpLoss` 开关。局外模型想要「这一场每点终局生命 = 0.6」做不到。
3. **药水按种类定价，不按槽位**。局外模型想说「第 2 栏那瓶对后面的首领战值 25 点」，只能按种类覆盖；同种两瓶无法区分。上限夹在 100。
4. **最大生命权重、复活惩罚、补给抵扣概率、炼制补回 9、战后回血表都是写死的常量**，而且其中最大生命权重有两份。
5. **终局首领、幕末首领的规则是硬编码分支**（`BossHpRelief`），不是定价参数。局外模型如果自带「下一场是首领、这一场的生命值更多」的判断，会和这里的规则叠加或冲突。

### 3.4 收拢方案（工作量：中）

1. 在 `SearchPolicy` 里加一个 `#[serde(default)] pricing: ResourcePricing`。默认值逐项等于现在的常量与规则，下面字段名均为暂定。
   - 生命：`hpCentiPerPoint{none, actClear, runEnding}`（默认 100/35/20）。
   - 最大生命：`maxHpGainCenti` / `maxHpLossCenti`（200/100）、`maxHpCountsOnRunEnding`（false）。
   - 药水：`potionSlotCostCenti: Vec<Option<i32>>`（按槽位，优先于按种类）、`potionCostByIdCenti`（取代现在的覆盖表，去掉 100 上限）、`generatedPotionCostCenti`（0）、`runEndingPotionCostCenti`（50）、`replacementCreditCenti`（直接给值，不再自己按 40% 掷）、`alchemizeRefillCenti`（900）、`replacedPotionFloorCenti`（50）。
   - 金币：`goldCentiPerPoint`（0，新增）。终局与开战的金币差进长期生命差。
   - 其他：`deathSavePremiumPct`（900）；`postCombatHeal` 改为可以直接给「战后无条件回血点数」，覆盖写死表；成长与遗物沿用现有的 `growthBudgets` / `relicCounterRules`。
2. `RootEvalBaseline::from_state_with_policy`（`eval.rs` 约 2300 行起）把 `pricing` 冻结进根基线。三处读它：
   - `compute_net_persistent_hp_delta_centi` 和 `compute_net_potion_opportunity_cost_centi`；
   - `evaluate_fast` 的基础分，把字面量 `2.0` 和 `weights::HP` 改成从根基线读；
   - `potion_cost_weight` 和推演。
   - 再删掉 `PotionValuationRegistry` 里的散落分支。
3. 宿主 DTO（`HostPolicyDto` 带 `deny_unknown_fields`，`host_wire.rs:80`）加同名可选字段；通用入口自动支持。
4. 验收：默认值下 `sts2 compare --exact`（`--dop 1`、不限时）在社区与恢复两份语料上逐字相同；再用定向单元测试覆盖「金币权重 > 0 时 HandOfGreed 路线排序」「槽位成本区分同种两瓶」。
5. **风险**：
   - 默认值必须逐位相同。浮点项 `2.0 * weights::HP` 与整数 centi 的换算顺序要原样保留，否则平分次序会变。
   - 外部定价只要偏离默认，就会改变搜索结果，这是预期行为。但现有的阈值是按 9 点药价调过的（第 2 阶段是否开付费药的判据 `can_any_paid_potion_improve_on`，自适应分级的「战损 ≥18」触发），定价大幅偏离时这些阈值就不再合适（推断）。

---

## 4. 多线程确定性与进程内调用形态

### 4.1 现状：`sts2-ffi` 的进程内入口

库名 `sts2_combat_rs`，`crate-type = ["cdylib", "rlib"]`（`sts2-ffi/Cargo.toml`），`ABI_VERSION = 1`（`sts2-ffi/src/lib.rs:23`）。导出函数如下（读码确认）：

| 函数 | 用途 |
|---|---|
| `sts2_rs_abi_version` / `sts2_rs_capabilities` | 版本与能力 |
| `sts2_rs_step_oracle`（`lib.rs:292`） | `OracleStepRequest{state: LiveStateJson, actions}` → 导入，执行动作序列，导出完整状态与随机数流 |
| `sts2_rs_solve_in_combat`、`_with_controls`（`lib.rs:372`、`:511`） | 通用入口：请求是 `InCombatSolveRequest{policy: SearchPolicy, rootStateJson}`，**`SearchPolicy` 全部字段都能下发** |
| `sts2_rs_solve_in_combat_host_v1`（`lib.rs:557`） | 游戏内宿主入口：`HostSolveRequest` + `HostPolicyDto`（字段白名单，`deny_unknown_fields`） |
| `sts2_rs_cancel_token_create` / `_cancel` / `_free` | 取消令牌，`Arc<AtomicBool>` |
| `sts2_rs_free_buffer`（`lib.rs:625`） | 释放返回的缓冲区 |

- 所有入口都包了 `catch_unwind`，出错时返回 `-1` 或错误 JSON。
- 内存归属：返回的缓冲区由 Rust 用 `Box<[u8]>` 分配后交出，调用方必须用 `sts2_rs_free_buffer` 恰好释放一次（`lib.rs:243-256`）。
- 进度回调是 `extern "C" fn(*const u8, usize, *mut c_void)`，会从搜索线程里调用（推断）。

**宿主入口的限制**（读码确认）

- 时间预算 `max(softTimeBudget, searchBudget).max(1)`（`host_wire.rs:773-776`），**永远限时**，结果依赖墙钟与机器负载。
- `allow_random_cards` 写死为 true（`:799`）。
- `max_turns` 写死：首领 40、其他 28（`:845`）。
- `evalWeightSet`、`accelerations`、`defeatRescue`、`transpositionEntryLimit` 等字段不在白名单里，只能取默认值。
- 偷窃字段恒为 0（`:1436`）。
- **结论：训练用的高频调用应走通用入口**，或者给宿主入口加「不限时」开关。

### 4.2 一次求解路径上的全局状态

| 全局 | 位置 | 常驻、多线程并发下的行为 |
|---|---|---|
| `PASS_RESOURCE_POOL`：`Mutex<Vec<PassResources>>`，最多留 2 套 | `sts2-search/src/coordinator.rs:679`，归还在 `:735-745` | 归还前 `reset_for_new_solve`（`:779-797`）：清空竞技场、置换表换代（`tt.reset_generation`，`:862`）、清掉缓存，容量保留。并发安全（互斥锁）。`search/parallel-refine` §2.1 实测「取到哪套资源不影响结果」（文档）。常驻内存会停在最大一次求解的水平 |
| `SEARCH_THREAD_POOLS`：按并行度懒建的 17 个 rayon 池 | `coordinator.rs:678`、`:687-698` | 并行度相同的并发求解**共用同一个池**，互相抢线程，结果不受影响，但耗时会受影响（推断） |
| 束宽组合每次新建 rayon 池 | `sts2-search/src/portfolio.rs:662-665` | 每次调用都创建、销毁线程，高频调用时开销可观（推断） |
| `TimeWatchdog`：限时时每一趟起一个线程 | `coordinator.rs:102-135` | 不限时（0）时不起线程 |
| `AUTOPLAYS`（线程局部，单动作自动出牌上限 1000） | `sts2-kernel/src/engine.rs:3171-3185` | 每个动作开始时重置，按线程隔离，安全 |
| 诊断用的 `ref_trace` / `opening_export`：全局计数 + 线程局部接收器 | `sts2-search/src/ref_trace.rs:34-37`、`opening_export.rs:14-17` | 只在显式安装时启用。全局计数大于 0 会让其他线程多做一次检查，但不写入，安全（推断） |
| `STS2_ADAPTIVE_TRACE` 环境变量（`OnceLock`） | `coordinator.rs:9067-9070` | 每个进程只读一次 |
| `EMPTY_STATIC_CTX`、内容元数据表（`LazyLock` / 静态表） | `coordinator.rs:681`；`sts2-content/src/relics/batch_a_m.rs:308`；`generated_ids.rs` | 只读，安全 |

**结论**：常驻、多线程并发调用**在内存上安全**；在每次求解都是 `dop=1`、不限时的前提下，**结果不依赖调用历史**（读码加文档）。依赖时序的只有两处：并行度大于 1，以及限时。

### 4.3 多线程不可复现的现状与依赖

- 现象：生产配置并行度 4 重复运行，节点数会变（例如 324936 / 324939 / 324942）；并行度 4 与 1 稳定地差几个节点（`docs/eval/reference-table-v2.md` §1.1-1.2，文档）。125 根里没有出现动作或成绩差异，但机制上不能保证。
- 原因：波次内多线程共享、边算边写的两个有损缓存，即回合边界推演缓存 `TurnRolloutCache` 和选择探针缓存 `ChoiceProbeCache`（含并行时的 L1）。缓存里先写进去的值决定结果（REFERENCE-V2 §1.3，文档）。
- 已有修复方案（REFERENCE-V2 §1.4）：让缓存值结果中性，或者「波次内只读、波次末确定地合并」。**另一个任务正在修**，本文不展开。
- 对上层的依赖关系：
  - 修好之前，训练与参照一律 `maxDegreeOfParallelism: 1`、`timeBudgetMs: 0`，靠「同时求解多场」来并行，例如 Python 侧开多个调用线程，每个调用 dop=1。
  - 修好之后才能在单场里用多线程，并要求逐字可复现。
  - 并行重解（`refine::solve_core_par`）只在 sts2-cli 里（`sts2-cli/src/refine.rs:821`），**ffi 入口没有重解**（`search/parallel-refine` §6，文档）。

### 4.4 状态创建、重置、复用的成本

- 每次调用都要做：JSON 解析成 `LiveStateJson`（serde）→ `import_live_state` 校验并建 `BattleState`（`snapshot.rs:1023` 起）。
- 单步接口每次还要 `export_live_state`，把完整状态写回 JSON（`lib.rs:195`）。
- 推断：对普通战（求解几万节点、几十到几百毫秒），JSON 往返在总耗时里占比有限；但对「单步推进 + 读状态」这类高频调用，JSON 会是大头。没有实测，`docs/PROFILE-*.md` 本次没读。
- 搜索内部的大头是打包局面：节点数 × 约 1.7 KB（`search/parallel-refine` §2.1，文档）。15 万节点的配置单路约 0.3–0.45 GB 峰值。
- **进程内库调用的缺口**：
  - 没有 PyO3 绑定。
  - 没有「常驻状态句柄」（建一次 `BattleState`，之后多次求解或单步，不再走 JSON）。
  - 现在的 `rlib` 可以直接调 `SearchEngine.solve_state_with_controls(&BattleState, &SearchPolicy, …)`（`sts2-ffi/src/lib.rs:471`），所以 PyO3 薄层可以绕开 JSON（推断）。
  - 求解接口不返回终局状态（第 2.4 节）。

### 4.5 面向普通战的极速档（候选，**需要协调者实测**）

决定耗时与内存的策略键：

- `beamWidth`、`maxNodes`：自适应分级的总预算 = `maxNodes × 10/3`，三级宽度 W、2.5W、3.33W（`coordinator.rs:9488-9500`；`docs/search/adaptive-tiers-fix.md` §1.1）。
- `useBeamWidthPortfolio`（打开才走自适应分级）。
- `defeatRescue`：只在一条胜路都没有时触发（`coordinator.rs:10441-10456`）。
- `postVictoryExtraTurns`（默认 4）、`maxCardBranchesPerNode`（默认 32，生产 64）、`maxTurns`、`transpositionEntryLimit`。
- 新颖搜索、早期探索、首领节奏搜索（默认关）。
- `accelerations`（默认大多开）。
- 重解：只在 CLI 里有。

两档候选：

| 键 | 「极速」候选 | 「快」候选 | 理由 |
|---|---|---|---|
| `useBeamWidthPortfolio` | true | true | 保留自适应分级：普通战第 1 级就收工时，后两级不跑 |
| `beamWidth` / `maxNodes` | 48 / 20 000 | 96 / 50 000 | 调试集（以精英与首领为主）上：2 万遗憾 387、5 万遗憾 264、15 万遗憾 255（ADAPTIVE-TIERS-FIX §2.1，文档）。普通战在 5 万下大概率接近生产配置（推断） |
| `maxCardBranchesPerNode` | 32 | 64 | 生产配置是 64 |
| `maxDegreeOfParallelism` | 1 | 1 | 可复现，并行放到场与场之间 |
| `timeBudgetMs` | 0 | 0 | 可复现，只按节点封顶 |
| `defeatRescue` | true | true | 只在找不到胜路时付费 |
| `postVictoryExtraTurns` | 4（不动） | 4 | 改小会改变终选，先不动 |
| `transpositionEntryLimit` | 65 536 | 默认 | 置换表不是内存大头（PARALLEL-REFINE §2.1），调小只是保守 |
| 新颖、早期探索、首领节奏、重解 | 关 | 关 | — |
| `maxTurns` | 28 | 28 | 与宿主入口一致 |

- 预估内存（推断）：极速档总预算约 6.7 万节点，单路峰值约 0.1 GB；快档约 0.3 GB。
- 需要实测的量：普通战子集上，两档相对生产配置的遗憾和胜负翻转根数，以及单场墙钟。
- 精英、首领战不应该用极速档（推断）。

---

## 5. `tools/lockstep-host/` 的可复用性

### 5.1 源文件分工（读码确认，行数用 `wc -l`）

**通用底座**

- `LockstepHost.csproj`（77 行）：
  - 把上游离线宿主目录下全部 `.cs` 编进来（`LockstepHost.csproj:45`）。
  - 程序集名必须是 `OfflineSearchHarness`（`:18`），因为 CombatSolver.dll 只对这个名字开放 internal。
  - 引用 publicize 过的 `sts2.dll`，以及 `GodotSharp`、`0Harmony`、`STS2-RitsuLib`、`CombatSolver.dll`。
- `LockstepProgram.cs`（65 行）：按子命令分发。
- `BundleRestorer.cs`（690 行）：把社区对局包恢复到原局第 1 回合。
  - 反射调用上游的 `LoadBundle` / `RestoreBundleToTurn1Playable`。
  - 两段重排牌堆：`CombatSetUp` 和 `CombatBegan`。
  - 覆盖 12 条跑局随机数流（`BundleRestorer.cs:622-651`）。
- `RestoreRunner.cs`（212 行）：导出 LiveStateJson 根状态和宿主请求。抓取本身用上游模组的 `InCombatLiveStateCapturer`。
- `run.sh`（34 行）：每次运行前后给存档目录、mods 目录、CombatSolver/Sentry 目录拍文件清单，有差异就以 99 退出。

**对拍专用**

- `RustLockstepFuzzer.cs`（1679 行）：逐步锁步对拍，每步子进程调 `sts2 step`。
- `RouteReplay.cs`（789 行）+ `PickMapping.cs`（253 行）：把 Rust 路线放回真游戏回放，选牌按身份映射。**这两份可以升级成通用件**（见 5.4）。
- `TargetedScenarios.cs`（256 行）：定向补漏场景。
- `LockstepCoverage.cs`（380 行）、`RelicTriggerProbe.cs`（325 行）：覆盖统计，挂只读 Harmony 探针。
- `VersusRunner.cs`（744 行）、`TimedVersusRunner.cs`（645 行）：C# 与 Rust 求解器对比，后者同时间预算。
- `GatekeeperExporter.cs`（132 行）：守门语料导出。
- Python 与 shell 辅助脚本。

**上游依赖**（`upstream/CombatSolver/tools/search/OfflineSearchHarness/`，只读）

- `GameBootstrap`：Godot 绕过补丁，约 30 个 Harmony 补丁，补丁总表在 `GameBootstrap.cs:23-47`、`:81-315`。
- `AssemblyBootstrap`、`MainLoopContext`：代替 Godot 帧循环。
- `MemorySaveStore`、`RealCombatDriver`：合成局，`RunState.CreateForNewRun` → `EnterRoomDebug`。
- `PlayerBeatReplayRunner`：原局恢复，`RunState.FromSerializable` → `SetUpSavedSingleplayer` → `EnterRoomDebug`，见 `PlayerBeatReplayRunner.cs:1337-1403`。

### 5.2 已满足

- 离线托管真游戏程序集，不需要 Godot，不碰真实存档（读码加文档）。
  - 存档层是 `MemorySaveStore` 加 `SaveManager.MockInstanceForTesting`。
  - `FileAccess` / `DirAccess.Open` 返回 null，`ShouldSave=false`。
  - 跳过 `SaveProgress` 和 `WriteReplay`。
  - `run.sh` 再做一层清单比对兜底。
- 从存档恢复整局，并进到指定战斗第 1 回合。
- 抓 LiveStateJson（开战后、第 1 回合可操作时）。
- **路线回放**：183 条路线里，181 条走得通的路线逐根与内核一致；7085 步全部映射成功，其中 575 步带选牌（`fidelity/replay-in-game` 文档）。
- 在 `Hook.AfterCombatEnd` 入口做快照，区分「战斗结束时」与「战后结算」（`RouteReplay.cs:157-178`，读码确认）。

### 5.3 作为局外外壳底座的缺口（按严重程度）

1. **没有出战交接，而且每场开头都清掉整局**。
   - `RealCombatDriver.CleanupActiveRun()` → `RunManager.CleanUp(graceful:false)`（上游 `RealCombatDriver.cs:105-141`，读码确认）。
   - 没有任何代码把战斗结果写回 `RunState`，一局不会延续到下一场。
2. **没有房间边界快照与分叉**。
   - 只有读入存档的路径（`RunState.FromSerializable`）。整个目录对 `ToSerializable` 只用在单张牌上（`BundleRestorer.cs:356`、`:542`）。
   - 推断：反过来做「`RunState.ToSerializable` → JSON → `FromSerializable`」是可行的分叉入口，但要一起保存 action / hook / choice / reward 编号（上游 `PlayerBeatReplayRunner.cs:1354-1357` 会快进这些编号）以及玩家级随机数流。
   - 现在的恢复**不恢复玩家级随机数流**，对拍时这部分整体忽略（`RustLockstepFuzzer.cs:1125`，读码确认）。
3. **没有驱动局外流程的入口**。
   - 地图、选牌、商店、事件、休息、奖励都没有入口。
   - 进房间用的是 `EnterRoomDebug(..., MapPointType.Unassigned)`（`PlayerBeatReplayRunner.cs:1401`），不走真实地图。
   - 合成局还在 Blitz 模式下跳过了 Neow（`RealCombatDriver.cs:360-365`）。
   - 资源和贴图一律返回 null，地图、商店的 Godot 节点都不可用，外壳只能走模型层 API。真实路径（`EnterMapCoord`、`RewardsSet.Offer`、商店购买）在 TestMode 加离线补丁下没有验证过（推断）。
4. **开战前后的一次性效果**。
   - 合成局的能力、充能球、能量在第 1 回合之后才注入，绕过了开战钩子（`RealCombatDriver.cs:149-154`、`:526`）。
   - 开战期间的选择由 `FallbackFirstCardSelector` 一律选第一个（`:144`）。
   - 外壳必须改成走原局路径；开战选择要么交给求解器，要么交给局外模型。
5. **抓取时机固定在开战后第 1 回合可操作时**（`VersusRunner.cs:20-22`、`GatekeeperExporter.cs:13-14`）。开战钩子（遗物开战效果、起手抽牌）已经在真游戏里执行过，内核从这之后开始，这一点是对的。但开战钩子里的选择（例如 STONE_CRACKER 挑牌）不由求解器决定。

### 5.4 推荐的出战交接：把路线放回真游戏，而不是写回状态

**流程**：

1. 外壳在真游戏里进房间，执行到第 1 回合可操作。
2. 抓 LiveStateJson，交给内核求解，得到动作路线。
3. 用 `RouteReplay` + `PickMapping` 在**同一个**真游戏战斗里逐步执行这条路线。
4. 原版自己执行 `EndCombatInternal` 全段（回血、MadScience、遗物减场、额外奖励、偷窃追回），然后进入 `RewardsSet` 奖励流程。
5. 外壳在房间边界做 `RunState` 快照。

**理由**：

- 第 2 节列出的战后副作用，这样全部由原版精确结算，不会重复，也不会遗漏。
- 内核不需要新增写回代码。
- 一致性已经实测：181/181 路线逐根一致（文档）。

**要补的**：

- 把 `RouteReplay` 从「对拍」改成「执行」。
- 回放途中真游戏与内核发散时（极少，例如 1.3 节的内核错），要有处理：从发散点重新抓状态、再求解剩余部分，即在线重解。
- 回放成本：串行 183 条路线墙钟 350 s，约每条 2 s（文档），比求解本身便宜（推断）。

**工作量**：外壳整体是**大**，分块如下。

| 块 | 内容 | 工作量 |
|---|---|---|
| a | 持续一局的驱动：去掉每场 CleanUp，走真实地图与房间入口 | 中～大 |
| b | 回放执行加发散重解 | 中 |
| c | `RunState` 序列化分叉：编号、玩家随机数流 | 中 |
| d | 奖励、商店、事件、休息的模型层 API 封装 | 大 |

**已知的坑**（从现有文档与代码归纳）：

- Harmony 绕过补丁必须在任何游戏代码运行之前装好（`GameBootstrap.cs:80`）。
- 自己加的补丁用独立的 Harmony ID，用完 `UnpatchAll`（`RouteReplay.cs:268`）。
- `TestMode.IsOn=true` 会改变 `ActionExecutor` 的同步分支，并关闭回放写入器与校验和（`GameBootstrap.cs:334`）。
- `OS.GetName` 被改成返回 `"Windows"`（`GameBootstrap.cs:218`）。
- 两版游戏的洗牌消耗随机数的方式不同（`fidelity/bundle-restore-probe` 文档）。这只影响恢复社区旧版对局包，外壳从头跑一局时没有这个问题。
- 每次运行必须经过 `run.sh`，并且确认没有游戏进程在跑。
- 不要用 Godot 加载外部 pck；离线宿主只走托管程序集（`docs/reference/upstream-host-on-mac.md`）。

---

## 6. 建议的实施顺序与分工

| 顺序 | 块 | 依赖 | 可以并行吗 | 冲突 | 验证只需要的定向场景 |
|---|---|---|---|---|---|
| 1 | 抓取器与内核的遗物私有键对齐（PumpkinCandle、BoneTea 等） | 无 | 可以，与 2、3、4 并行 | 改上游抓取器（只读副本）要另开补丁；Rust 键名改动与改 `sts2-content` 遗物的任务冲突 | `rc-tgt1 f32` 定向对拍，加一张带 `_combatsLeft` 的开战场景 |
| 2 | 统一定价结构 `ResourcePricing`（第 3.4 节） | 无 | 可以 | **与正在调 `eval.rs` 的任务冲突**（评估权重、节点分实验），需要排期错开 | 默认值下 `compare --exact --dop 1` 两份语料逐字相同；3 个定价单元测试 |
| 3 | 多线程缓存结果中性 | 无 | **另一任务在做** | 与 2 同在 `sts2-search`，但改的文件不同（`rollout.rs` / `coordinator.rs` 的缓存与 `eval.rs`），合并时注意 | REFERENCE-V2 §1.4 的 `q001-q04` / `q001-q09` 并行度 1 与 4 逐字相同 |
| 4 | 进程内调用：PyO3 薄层、常驻状态句柄、求解返回终局状态、宿主入口加「不限时」 | 2（定价字段要先定） | 可以和 1、3 并行 | 改 ffi 的 ABI 要升 `ABI_VERSION`，与游戏内桥接协调 | ffi 冒烟测试；同一请求走 JSON 和走句柄结果逐字相同 |
| 5 | 导出 `CombatSettlement` 校验数据（成长计数、生成药水掩码、未追回偷窃） | 无 | 可以 | 改 `snapshot.rs` 与改快照的任务冲突 | 往返测试；带 Feed / Alchemize / GremlinMerc 的 3 个场景 |
| 6 | 极速档实测与选定 | 3 修完更好（可复现） | — | 占用机器，要等回归跑完 | 普通战子集，两档候选各 r0 一遍 |
| 7 | 外壳 a～d（第 5.4 节） | 1、4；b 依赖回放工具 | a/c 与 b 可以并行，d 最后 | 改 `tools/lockstep-host/`，与对拍工具共用文件；建议另开目录，只引用通用件 | 单局 3 场（普通、精英、首领各 1）连续跑完；战后快照与原版逐字段一致；`run.sh` 清单无差异 |

**不要做的**：不要在内核里补战后段（第 2.5 节改法 C）。真游戏回放已经能精确给出战后段，在内核里重写一遍，只会多一份需要对拍的代码。

---

## 7. 本次没读到或没核实的

- `docs/PROFILE-*.md`：JSON 编解码与建状态的耗时占比没有核实，第 4.4 节的判断是推断。
- 卡池只比了张数，没有逐张比成员；Event / Token 池内核没有，没有核实是否有效果用到。
- 上游抓取器 `InCombatLiveStateCapturer` 只看了文档和子代理的摘要，没有逐个核对字段。
- 原版战后流程（`RewardsSet`、商店、事件）的模型层 API 能否在离线 TestMode 下跑通，完全没有验证。
- 节点分里 `growth_reward_count × 5000` 这类额外项对外部定价的敏感度没有分析。
- 极速档参数全部没有实测。
