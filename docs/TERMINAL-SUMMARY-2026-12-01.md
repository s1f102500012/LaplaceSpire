# 终局摘要与进战完整性（2026-12-01）

分支 `kernel/terminal-summary`。约定见 `LAPLACE-INTERFACE-DECISIONS-2026-12-01.md` 第 2 节：出战一律把内核路线放回真游戏逐步回放，战后段由原版自己走；内核另外导出一份**终局摘要**，只用来校验回放结果是否与内核一致，**不用来写回游戏状态**。内核没有、也不打算实现战后段（`AfterCombatEnd` / `AfterCombatVictory`）。

标注约定：「实测」是本轮运行的输出；「读码」是读两边源码确认的；「推断」是没有验证的判断。原版只给类名与方法名，不摘录源码。

## 结论

- **终局摘要已导出**：`sts2_rs_step_oracle` 与 `sts2 step-host` 的响应在 `outcome = "CombatEnded"` 时多一个可选字段 `terminalSummary`，现有字段不变；常驻句柄的 `returnFinalState` 复用同一个导出函数，**不改 `resident.rs` 就带上了摘要**（`sts2-ffi/tests/terminal_summary.rs` 的 `resident_final_state_carries_terminal_summary` 验证）。
- **缺省情况下搜索结果逐位不变**（实测）：社区语料 10 根（生产配置、`--dop 1`、不重解）改动前后 `sts2 compare --exact` 动作序列与展开节点数全部相同；另加 2 根偷窃根（地精佣兵、盗贼跳蚤）也全部相同。详见第 6 节。
- **21 条路线放回真游戏核对**（实测，离线宿主、经 `run.sh`，存档 / mods / CombatSolver 目录前后无差异）：结局 21/21 一致；新字段 7 项（跑局级随机数流、玩家级随机数流、牌组、牌组牌私有数值、遗物跨战计数、药水栏与生成标记、可追回金币）**21/21 全部一致**。覆盖不到的类别：「小偷被杀、金币或牌被追回」在现有语料里找不到能走出来的路线，只有单元测试（第 8 节）。
- **进战完整性**：不认识的 ID 整次失败并给出 `errorCode = "UnknownId"` 与 `unknownId = {kind, id}`；随机数流名不认识也算；快照带来的随机生成池与内核静态池逐张核对（`importWarnings`）；`allowRandomCards` 有了名副其实的新名 `allowRngPotions`（输入时等价，序列化仍写旧名）。第 7 节逐条写做了什么、没做什么。

## 1. 出口与调用

| 出口 | 怎样拿到摘要 | 「开战」口径 |
|---|---|---|
| `sts2_rs_step_oracle` / `step_oracle_json` | 响应的 `terminalSummary`（只在 `CombatEnded`） | 这次请求导入的状态 |
| `sts2 step-host <请求>` | 同上（响应结构同 `step`） | 同上 |
| 常驻句柄 `returnFinalState: true` | `finalState.terminalSummary` | 求解请求导入的根状态 |
| Rust 直接调 | `sts2_kernel::build_terminal_summary_from_import(&end, won)`（用导入时记下的基线）；或 `build_terminal_summary(&root, &end, won)`（自己给根） | 见左 |

- 基线：`import_live_state` 在建状态时把「导入那一刻」的生命、最大生命、金币、药水栏、牌组（含附魔与私有字段）、遗物、16 条随机数流计数记成 `TerminalBaseline`，挂在 `RootStaticContext.terminal_baseline`（`Arc`，随静态上下文共享）。所以单步出口、常驻句柄的回放都不需要另传根状态。
- 从开战第 1 回合导入时，基线就是开战状态（外壳的正常用法）。从战斗中途导入时，基线是导入那一刻，`delta` / `changes` 只含导入之后的部分（见第 9 节第 1 条）。
- 摘要是纯函数，只读状态，不改任何东西。代码：`sts2-kernel/src/terminal_summary.rs`。

## 2. 字段表

取值时刻一律是**内核返回 `CombatEnded` 的那一刻**，对应原版 `CombatManager.EndCombatInternal` 里 `Hook.AfterCombatEnd` 的入口（之前只有 `ReviveBeforeCombatEnd`，单人胜利时无作用，读码）。真游戏一侧的比较点是 `tools/lockstep-host/RouteReplay.cs` 在同一入口用 Harmony 前缀取的快照（败局不经过那里，取当时的值）。

「来源」一栏：**已有** = 内核原来就追踪、只是没导出；**新记账** = 这次新加的纯记账字段（不影响任何结算）；**派生** = 由开战基线与终局状态算出。

| 字段 | 含义 | 内核里的出处 | 来源 | 与真游戏的比较点（`summaryCmp` 的键） |
|---|---|---|---|---|
| `schema` / `ended` / `won` | 格式版本（1）；战斗已判出胜负；胜负 | `StepOutcome::CombatEnded{won}`、`state.is_in_progress` | 已有 | 结局比较（原有） |
| `hp` / `maxHp` `{start,end,delta}` | 生命、最大生命 | `player.current_hp` / `max_hp`；开战值取基线 | 已有 + 派生 | 结局比较（原有） |
| `gold.{start,end,delta}` | 金币 | `player.gold` | 已有 + 派生 | 结局比较（原有） |
| `gold.recoverableOnVictory` | 被偷的金币里胜利后原版会还回来的数额 | `semantic_history.gold_recoverable_on_victory`：持有 `HeistPower` 的敌人死亡时（`BeforeDeath`，持有者 = 死者）累加其层数 | **新记账** | `recoverableGold`：房间 `ExtraRewards` 里 `GoldReward(wasGoldStolenBack)` 的数额之和（只在胜局比） |
| `gold.goldWasStolen` | 地精佣兵偷过金币后被打死（原版 `GremlinMercNormal.MarkGoldStolen`，影响战后金币掉落比例） | `state.gold_was_stolen` | 已有 | —（战后段才用） |
| `potionSlots[]` `{slot,start,end,status,generatedInCombat}` | 每栏终局：`empty` / `original` / `generated`，「战斗中生成」标记 | `player.potion_slots`；`player.combat_generated_potion_mask`（`try_to_procure` 置位，用掉 / 丢弃清位） | 已有（掩码原来导不出） | `potions`：每栏 ID + 生成标记（真游戏一侧由 `Player.AddPotionInternal` 只读后缀按实例记下这场战斗加进栏的药水） |
| `growth` | 10 类成长计数（HandOfGreed、TheHunt、Feed、Royalties、Alchemize、GeneticAlgorithm、TheScythe、Goopy、ForbiddenGrimoire、MadScience） | `semantic_history.growth_rewards` | 已有（原来导不出） | 不直接比（原版没有这个概念）；效果分别落在牌组私有数值、最大生命、金币、药水栏上，那些都比了 |
| `deck.end[]` | 终局牌组（内核口径），每张：柄号、ID、升级、附魔与层数、私有字段 | `player.deck` + 牌组版本的 `CardInst` / `CardExtension` | 已有 | `deck`：Rust `end` 对真游戏 `player.Deck`（身份键 ID、升级、附魔与层数；先比次序，不同再比成员）。第八轮前误把 `returnedByThiefDeath` 并进来比（见第 9 节第 3 条） |
| `deck.changes[]` | 相对开战的永久变化：`removed`（附原因 `stolenBySwipe` / `other`）、`added`、`transformed`、`upgraded`、`enchantmentChanged`、`fieldsChanged`（逐键 `start` / `end` / `intDelta`） | 基线牌组对终局牌组，按柄号对应 | 派生 | `deckFields`：Rust 牌组牌的私有字段对真游戏同一张牌在具体类型上声明的同名 int / bool 字段（按位置或同键名次对应） |
| `deck.returnedByThiefDeath[]` | 盗贼死亡时原版要还回的牌：战斗结束那一刻**不在牌组里**，战后奖励界面领取 `SpecialCardReward` 时才进牌组（第八轮更正） | `semantic_history.thief_returned_deck_cards`：持有 `SwipePower` 的敌人死亡时记下 `StolenCard` 的牌组柄 | **新记账** | `thiefReturnedCards`：对真游戏房间 `ExtraRewards` 里 `SpecialCardReward` 的牌（只在胜局比，与 `recoverableGold` 同类） |
| `relics[]` `{index,relicId,stackCount,isWax,isMelted,presentAtStart,persistentFields[],changedPrivateFields[]}` | 每件遗物：原版跨战计数（`[SavedProperty]` 属性）的开战值、终局值、是否变了；全部私有字段里变了的键 | `player.relics[].private_fields`；属性名 → 内核键的表在 `relic_persistent_fields` | 已有 + 派生 | `relicCounters`：内核有值的跨战计数逐项对真游戏同名 `[SavedProperty]` 属性；内核没有那个键的列在 `relicCountersUntracked`（只记真游戏值） |
| `rng.run[]` / `rng.player[]` `{stream,start,end,consumed}` | 12 条跑局级、4 条玩家级随机数流的计数 | `run_rngs` / `player_rngs` 的 `counter`；开战值取基线 | 已有（原来只有 10 条的字词） | `rngRun`：终局计数与消耗都比；`rngPlayer`：只比消耗（恢复不还原玩家级流的绝对计数） |
| `postCombatPending[]` `{sourceKind,id,hook,affects,consumesRng,basis,conditionMet}` | 终局时场上「原版战后段会改变跨战状态」的遗物 / 能力 / 牌 / 遭遇，只列名字与依据 | 静态表 + 终局状态 | 派生 | 不逐项比；用真游戏战后的生命 / 最大生命 / 金币变化对照过（第 5 节） |
| `postCombatCoverage` | 清单的覆盖说明 | 常量 | — | — |

DTO 也补了 4 个可选字段（`growthRewards`、`combatGeneratedPotionMask`、`goldRecoverableOnVictory`、`thiefReturnedDeckCards`）：只在非零 / 非空时导出，所以开战第 1 回合的根状态导出与旧版逐字相同；导入时有就还原，链式单步（拿上一步导出的状态再导入）不丢。

## 3. 哪些变化带出战斗、哪些不带（按类，读码）

原版战斗里的牌是牌组牌的副本；只有显式改「牌组版本」（`DeckVersion`）或牌组本身的操作会带出战斗。

| 类 | 带出战斗吗 | 依据与内核处理 |
|---|---|---|
| 生命、最大生命（含喂食 Feed、复活） | 带出 | 直接改玩家生物。内核同 |
| 金币（贪婪之手、遗物给的、偷窃扣的） | 带出 | `PlayerCmd.GainGold` / `LoseGold`。内核同；偷回的不在战斗内发（见下） |
| 按牌实例的成长：遗传算法 GeneticAlgorithm（`_currentBlock` / `_increasedBlock`）、镰刀 TheScythe（`_increasedDamage`）、炫技 ShowOff（`_currentAim` / `_increasedAim`）、附魔 Goopy（层数） | 带出 | 原版同时改战斗副本与 `DeckVersion`；内核同时改战斗牌与牌组柄的私有字段 / 附魔层数，摘要按 `fieldsChanged` / `enchantmentChanged` 导出。原版里引用 `DeckVersion` 的战斗模型只有这几张加 SwipePower、ThievingHopper（读码，全目录检索）。**没有「仪式匕首」**：v0.114.0 没有这张牌 |
| 被盗贼偷走的牌（ThievingHopper 的 Swipe） | 带出（从牌组移除） | `CardPileCmd.RemoveFromDeck`。内核同（`deck.changes` 记 `removed`、原因 `stolenBySwipe`） |
| 盗贼死亡时还牌 | 带出，但在战后奖励界面才进牌组（第八轮更正：原来写成「战斗内立即加回」） | `SwipePower.BeforeDeath` → `RunState.AddCard`（只把牌登记回跑局的牌集合，不放进牌组）+ `AddExtraReward(SpecialCardReward)`；`SpecialCardReward.OnSelect` → `CardPileCmd.Add(…, Deck)`。内核不发，记 `returnedByThiefDeath` |
| 偷走的金币被追回 | 带出，但在战后奖励界面才发 | `HeistPower.BeforeDeath` → `AddExtraReward(GoldReward(wasGoldStolenBack))`。内核不发，记 `recoverableOnVictory` |
| 药水：用掉、战斗中生成（Alchemize、EntropicBrew 等）、自动触发（FairyInABottle） | 带出 | 药水栏是玩家的。内核同，另有生成掩码 |
| 遗物跨战计数（`[SavedProperty]`：PenNib、Nunchaku、IronClub、TuningFork、GalacticDust、HappyFlower、Pendulum、LizardTail 等） | 带出 | 计数存在遗物对象上。内核同（私有字段） |
| 遗物只在战斗内的计数（Kunai、Shuriken、OrnamentalFan 的本回合计数等，非 `[SavedProperty]`） | 不带（原版在 `AfterCombatEnd` 重置） | 摘要的 `changedPrivateFields` 会列出它们的变化，`persistentFields` 不列 |
| 战斗内对牌的修改：升级（Armaments 等）、变化（Transform：战斗副本不在牌组堆）、费用、关键词、临时效果 | 不带 | 原版 `CardCmd.Transform` 只有牌在牌组堆时才动牌组；这些都只动战斗副本。内核同 |
| 战斗中生成的牌（发现、随机生成、复制） | 不带 | 不进牌组 |
| 能力（Strength 等） | 不带 | `Player.AfterCombatEnd` 清掉 |
| 战后段才发生的（回血、MadScience 升级、PumpkinCandle 减场、额外奖励等） | 带出，但不在内核口径里 | 见第 5 节清单 |

## 4. 新字段与搜索侧

| 字段 | 位置 | 打包 | 规范化键 / 局面哈希 | 理由 |
|---|---|---|---|---|
| `gold_recoverable_on_victory` | `SemanticHistory` | 进（成长块标志字节的位 1，非零时才写一个变长整数） | **不进** | 纯记账，不影响之后的任何结算与评估；同局面只差这个字段时视为同一局面（金币、敌人存亡已经在键里，实际上不会只差它） |
| `thief_returned_deck_cards` | `SemanticHistory` | 进（标志字节的位 2，非空时写长度与柄号） | **不进** | 同上 |
| `terminal_baseline` | `RootStaticContext`（`Arc`） | 不进（静态上下文本来就不打包） | 不进 | 只读，搜索不读 |
| 已有的 `growth_rewards`、`combat_generated_potion_mask` | 不变 | 不变 | 不变（原来就在键里，评估要用） | — |

- 打包为空时字节与改动前**逐位相同**（标志字节原来只取 0 / 1，现在多两个位），解包时空位清零（复用输出缓冲也不残留）。单元测试 `packer::tests::terminal_ledger_roundtrips_and_stays_out_of_dedup_keys`：往返相等、空时字节不变、三种去重键与有无记账无关。
- 评估、剪枝、终选都不读这两个字段。

## 5. 「需要战后段处理」清单

只列名字与依据，不执行。覆盖范围（读码，v0.114.0）：`Models.Relics` / `Powers` / `Cards` 里覆写 `AfterCombatEnd`、`AfterCombatVictoryEarly`、`AfterCombatVictory` 的全部 50 个类中**会改跨战状态**的那些，加上 `CombatRoom.OnCombatEnded` 的金币比例和 `HeistPower` / `SwipePower` 死亡时加的额外奖励，以及战后加牌引起的连锁。只重置战斗内状态或只改显示的（Kunai、Shuriken、Pocketwatch、HappyFlower 的状态灯等 30 多个）不列。

| 来源 | 钩子 | 改什么 | 条件（`conditionMet`） | 战后消耗的随机数流 |
|---|---|---|---|---|
| BurningBlood、BlackBlood | AfterCombatVictory | 回血 | 胜利且存活 | — |
| MeatOnTheBone | AfterCombatVictoryEarly | 回血 | 胜利、存活、生命不高于一半 | — |
| ChosenCheese | AfterCombatEnd | 最大生命（`GainMaxHp` 同时回同样多的生命） | 总是 | — |
| PumpkinCandle | AfterCombatEnd | 剩余场数减 1 | 总是 | — |
| WongosMysteryTicket | AfterCombatEnd | 场数加 1 | 总是 | — |
| FishingRod | AfterCombatEnd | 计数加 1，逢周期升级一张牌组牌 | 普通战 | NonCombatGeneration |
| ToyBox | AfterCombatEnd | 计数加 1，逢周期熔掉蜡制遗物 | 原版判断 | — |
| SwordOfStone | AfterCombatVictory | 精英战计数加 1，够数换成 SwordOfJade | 精英战 | — |
| WarHammer | AfterCombatVictory | 随机升级牌组牌 | 精英战 | NonCombatGeneration |
| PaelsTooth | AfterCombatEnd | 取回一张存牌加入牌组并升级 | 存活且有存牌 | Rewards |
| ImprovementPower（MadScience） | AfterCombatEnd | 按层数随机升级牌组牌 | 层数 > 0 | **CombatCardSelection**（跑局级） |
| ForbiddenGrimoirePower | AfterCombatEnd | 删牌额外奖励 | 层数 > 0 | — |
| RoyaltiesPower | AfterCombatEnd | 金币额外奖励 | 层数 > 0 | — |
| Guilty（牌） | AfterCombatEnd | 在牌组里时计数加 1，满 5 场移除 | 原版判断 | — |
| 遭遇（偷过金币的地精佣兵） | CombatRoom.OnCombatEnded | 战后金币掉落比例 | `goldWasStolen` | — |
| HeistPower / SwipePower | BeforeDeath（额外奖励） | 偷回的金币 / 还回的牌（领取 `SpecialCardReward` 时才进牌组，连锁触发下面的「牌进牌组」遗物） | 记账非零 | — |
| LuckyFysh、BingBong、BookOfFiveRings、DarkstonePeriapt（连锁） | AfterCardChangedPiles | 战后段加牌进牌组时：金币 / 再加一张 / 计数与回血 / 诅咒加最大生命 | 原版判断 | — |
| DragonFruit（连锁） | AfterGoldGained | LuckyFysh 的金币触发加最大生命 | 原版判断 | — |

- 败局清单为空：原版败局不走 `EndCombatInternal`。
- 实测对照（21 条里 19 条胜局）：真游戏战后（`Hook.AfterCombatEnd` 之后）生命 / 最大生命 / 金币有变化的 12 条，全部能由清单解释：燃烧之血 +6（9 条）；ChosenCheese 最大生命 +1 且回 1（2 条，生命 +7 / +13，后者另有 MeatOnTheBone +12）；`q006-o021` 金币 +15 = PaelsTooth 加牌 → LuckyFysh 连锁（这条是本轮发现、补进清单的）。清单里列了但没看到变化的都是条件不满足或只改计数（SwordOfStone 在非精英战、WarHammer 在普通战）。
- 覆盖不全：奖励界面本身（`RewardsSet`、`ModifyRewards`、`AfterRewardTaken`、AmethystAubergine 一类改奖励的遗物）、跑局修正 `RunModel.OnCombatFinished`、存档与成就、多人内容不在清单里；连锁只追了一层加牌与一层金币。

## 6. 缺省情况下搜索结果逐位不变（实测）

- 做法：改动前的二进制（分支起点 `ae034a0` 构建）与改动后的二进制，同一组根、生产配置 `tools/policy-lab/policies/prod.json`（首领房 `prod-boss.json`）、`--dop 1`、不重解，`sts2 bench` 后 `sts2 compare --exact`。
- 社区语料 10 根（`corpus/community/scenarios` 按文件名每 6 根取 1：q001-q04、q001-q10、q006-o021、q007-o027、q008-o033、q009-o039、q010-o045、q012-o051、q013-o057、q014-o063）：**完全一致：10 根的动作序列与展开节点数全部相同**（合计节点 992 816）。
- 另加 2 根偷窃根（`q008-o034` 地精佣兵、`q010-o042` 盗贼跳蚤，记账字段会变成非零的那类）：**完全一致**。
- 合并主线（`3d88f34`：常驻句柄入口、搜索资源池可由调用方持有）之后的最终二进制，对同一个改动前基线再比一次：10 根与 2 根偷窃根**仍然完全一致**（实测）。所以主线的合并与本分支的改动都不改变缺省搜索结果。

## 7. 进战完整性（审计第 1.3、1.4 节）

| 条目 | 处理 | 说明 |
|---|---|---|
| 1. 抓取器漏写遗物私有键（PumpkinCandle 等） | 已在主线修过 | `tool/capture-gaps` 分支（8aa0bc1）；本轮只在摘要里按抓取器的键名对应原版属性 |
| 2. 不认识的 ID 整体失败 | **做了** | 导入遇到不认识（或认识但没实现）的牌 / 遗物 / 能力 / 药水 / 怪物 / 附魔 / 苦痛 / 充能球 / 角色 / 支配 / 跑局修正 / **随机数流名**（原来静默跳过，现在也失败）时整次失败。单步出口：`outcome = "Unsupported"`、`errorCode = "UnknownId"`、`unknownId = {kind, id}`；通用求解入口：`errorCode = "UnknownId"`。**没有新增错误变体**：导入阶段的 `KernelErrorKind::Unsupported` 一律就是「不认识的 ID」，靠调用阶段区分（`sts2_combat_rs::import_error_response` / `import_error_codes`）。这样常驻句柄与宿主入口原来把它映射成「不支持」的行为不变，另一个分支直接用 `import_error_codes` 就能拿到 `UnknownId` |
| 2'. 随机生成池核对 | **做了** | `sts2-ffi/src/import_check.rs`：快照带来的 6 个池与内核静态池逐张核对，告警放在响应的 `importWarnings`：`poolExtra`（快照有、静态池没有）、`poolOrder`（不是静态池按同一次序的子序列；角色、无色、诅咒、塔罗池才比）、`poolMissing`（静态池有、快照没有的个数，未解锁，正常）。另外离线核对了静态池本身：9 个池与原版 `CardPools/*CardPool.cs` **成员与次序完全相同**（实测，脚本比对生成表与反编译源）。124 个能导入的抓取根状态里 `poolExtra` / `poolOrder` 都是 0 |
| 3. `allowRandomCards` 名不副实 | **做了** | 加名副其实的新名 `allowRngPotions`：直接反序列化 `SearchPolicy` 的入口（通用求解入口、`sts2 solve` / `bench` 的策略文件）两个名字等价，行为不变。**序列化仍写旧名 `allowRandomCards`**：常驻句柄（`resident.rs`）与 `sts2` 的策略文件都按「序列化后的键」校验覆盖表，改序列化名会让现有宿主发的 `allowRandomCards` 被拒（实测：先试过改序列化名，`sts2-ffi --test resident` 6 条失败，报 `unknown policy key policy.allowRandomCards`），而 `resident.rs` 不在本任务改动范围。所以常驻句柄现在只认旧名，要认新名得在它的覆盖表合并前加同样的别名映射（`sts2-cli/src/policy.rs` 的 `normalize_aliases` 可照抄）。Rust 字段名沿用旧名，读它用 `SearchPolicy::allow_rng_potions()` |
| 4a. 静默丢失：生成药水掩码导入置 0、成长计数不进 DTO | **做了** | DTO 加可选字段，导入时还原（第 2 节末） |
| 4b. 静默丢失：不认识的随机数流名 | **做了** | 见第 2 条 |
| 4c. 静默丢失：不认识的 JSON 键（DTO 没有 `deny_unknown_fields`） | 没做 | 抓取器与 Rust 自己的导出都会带内核不读的键（如宿主请求平铺进来的字段、各版本新增字段），一刀切报错会让现有语料全部导入失败；要做得先列白名单，工作量中，留给协调者定 |
| 4d. `Daily` 导入为 `Standard` | 没做 | 内核没有每日挑战的修正逻辑；按 `Standard` 跑与原版在战斗内是否有差，要逐个修正读码，范围外（单人进阶 10 不涉及） |
| 4e. `removed_from_state` 的牌导出时被过滤 | 没做 | 不是丢失：柄号保留（导出不重编，导入取「现存最大柄 + 1」与导出的 `nextCardHandle` 的较大者），只影响「被彻底移出战斗的牌」本身，战斗内不再用到 |
| 5. 嵌套选择不支持 | 没做 | 工作量中（每个续行点都要对照原版加帧并对拍），出现时整场报 `Unsupported`（执行期，不是 `UnknownId`），宿主可回退 |
| 6. 转译不一致的 5 张、遗物未覆盖的 4 件 | 没做 | 属于规则核对，不是接口；不在本任务范围 |

## 8. 21 条路线的真游戏核对（实测）

- 做法：`tools/lockstep-host/RouteReplay.cs` 在胜利那一刻（`Hook.AfterCombatEnd` 入口）把第 2 节的比较点与 Rust 最后一步响应的 `terminalSummary` 逐项比，结果在 `results.jsonl` 每行的 `summaryCmp`；`replay_routes.py report` 汇总。运行经 `run.sh`，运行前 `pgrep -x SlayTheSpire2` 无游戏进程；存档目录 4921 项、mods 目录 503 项、CombatSolver/Sentry 74 项前后清单无差异；墙钟 40.5 s。合并主线、把摘要改成「导入时记基线」之后用最终二进制又跑了一遍（墙钟 54.8 s），结果相同（21/21 全部一致）；但这一遍 `run.sh` 报告存档目录与 CombatSolver 目录有差异，见下面「运行记录」。
- 路线：恢复语料生产配置现解（`prod-r0`）18 条 + 手工求解 3 条（`craft-*`，见下）。挑选按 Rust 摘要分类。

| 类别 | 路线 | 条数 |
|---|---|---|
| 成长牌 / 成长计数 | `q003-o008`（遗传算法，败局，牌组私有数值比了 2 项）、`q003-o010`（炼制 Alchemize）、`q009-o037`（TheHunt）、`q012-o052`（贪婪之手，金币 +25）、`q010-o042` ×2（炼制） | 6 |
| 随机生成牌（CombatCardGeneration 有消耗） | `q011-o046`（52 次）、`q012-o054`（26）、`q010-o045`（8）、`q010-o041`（7）、`q014-o061`（7）、`q013-o060`（6）、`q014-o062`（2）、`q011-o048`、`q003-o008`（各 1） | 9 |
| 生成药水留到终局 | `q010-o042 craft-genpot`（炼制生成的敏捷药水留在第 0 栏） | 1 |
| 偷窃 | `q008-o034 craft-theft`（地精佣兵偷光 52 金币，肥地精逃走）、`q010-o042 craft-theft`（盗贼跳蚤偷走一张牌后逃走） | 2 |
| 遗物跨战计数 | `q001-q05` / `q001-q06`（LizardTail 用掉、Pendulum、HappyFlower）、`q013-o057`、`q009-o039`（Byrdpip）、`q013-o058`（败局，TuningFork、Nunchaku）、`q014-o061`（GalacticDust）等，共比了 32 个计数值 | 多条 |
| 战后段清单 | `q006-o021`（PaelsTooth → LuckyFysh）、`q011-o048`（MeatOnTheBone、ChosenCheese）、`q003-o010`（ChosenCheese） | 3 |

| 项 | 一致 | 备注 |
|---|---|---|
| 结局（胜负、终局生命、最大生命、金币、用药） | 21/21 | 原有比较 |
| `rngRun`（12 条跑局级流的终局计数与消耗） | 21/21 | 消耗非零的流：Shuffle、CombatCardGeneration（最多 52 次）、CombatPotionGeneration、CombatCardSelection、Niche、MonsterAi 等 |
| `rngPlayer`（4 条玩家级流的消耗） | 21/21 | 这 21 条里玩家级流在战斗中都没有消耗，所以这一项只说明「两边都是 0」 |
| `deck`（牌组成员与次序） | 21/21 | 含盗贼偷走后逃走的那张牌（两边都少一张） |
| `deckFields`（牌组牌私有数值） | 21/21 | 只有 `q003-o008` 有可比的（遗传算法 2 项） |
| `relicCounters`（内核追踪的跨战计数） | 21/21 | 32 个值 |
| `potions`（每栏 ID 与生成标记） | 21/21 | `craft-genpot` 一条验证了「生成」标记为真的情形 |
| `recoverableGold` | 21/21 | 全部是 0 = 0：没有走出「肥地精被杀」的路线 |

- 运行记录：第二遍运行时真游戏本体正在运行（进程名是带空格的 `Slay the Spire 2`，15:01 启动，不是本任务启动的），`pgrep -x SlayTheSpire2` **匹配不到这个进程名**，所以运行前检查显示「无游戏进程」。`run.sh` 报告的差异全部能归到那个游戏进程：存档目录里是 `ModLaunchManager` 的会话统计、`combat-solver-routes/` 的路线缓存增删、`logs/CombatSolver/<游戏进程号>-…/` 下的日志；CombatSolver 目录里是 `run-statistics-v1` 的一个文件。离线宿主不写这些（第一遍在游戏未运行时清单零差异）。发现后没有再运行宿主，没有动游戏进程。**建议把 `run.sh` 与各文档里的检查改成 `pgrep -f "Slay the Spire 2"` 或 `pgrep -x "Slay the Spire 2"`，两种进程名都查。**
- 手工求解的 3 条：两根偷窃根（`q008-o034`、`q010-o042`）没有宿主请求，根状态用 `corpus/restored/roots/` 里的抓取根、策略加 `theftPolicy: PreserveResources`（求解器在两根里都没法在逃跑前杀掉小偷）；生成药水那条用 `pricing.generatedPotionCredit: true` 加三档药价 60（让求解器愿意留着生成的药水）。
- 挑不到的类别：**「金币被追回」「牌被还回」**——现有语料里能回放的只有这两根偷窃根，求解器在两根里都杀不掉逃跑前的小偷。这两项只有单元测试（`gold_recoverable_when_heist_holder_dies`、`swipe_card_returned_on_thief_death`）。**镰刀 / 炫技 / Goopy 的按实例成长**也没有路线（语料里没出现）。
- 顺带发现：`q008-o034` 从第 17 步（打死地精佣兵、生成肥地精与鬼祟地精）起新生成怪物的随机数状态与真游戏不同，6 步有实质差异，结局不受影响。原因是这根没有宿主请求，根状态缺 `mapCol` / `mapRow`（缺省 0），而内核按地图坐标给新生成的怪物定种子（`commands/creature.rs`）。是回放工具的输入问题，不是内核错；有宿主请求的根不会这样。

## 9. 已知的边界与坑（给外壳实现者）

1. **「开战」口径是导入那一刻。** 外壳从开战第 1 回合抓状态、交给内核，就是开战口径。如果从战斗中途导入（房间中途分叉、在线重解剩余部分），`delta` / `changes` / `consumed` 都只含导入之后；要整场的变化，自己拿开战时的值相减。成长计数同理（除非导入的状态带了 `growthRewards`，Rust 自己导出的会带）。
2. **取值时刻对应 `Hook.AfterCombatEnd` 入口，不是战斗结束后的 `RunState`。** 回放校验时要在同一时刻取真游戏的值。之后原版还会：回血（燃烧之血等）、加最大生命（ChosenCheese）、改遗物计数（PumpkinCandle 减 1 等）、升级牌组牌、加额外奖励，**并消耗随机数流**（ImprovementPower 用跑局级 CombatCardSelection；FishingRod / WarHammer 用玩家级 NonCombatGeneration；PaelsTooth 用玩家级 Rewards）。在战后再比流计数会对不上。
3. **偷回的金币与还回的牌都是战后奖励。** `gold.end` 不含 `recoverableOnVictory`，`deck.end` 不含 `returnedByThiefDeath`，两者在原版里都要到奖励界面领取才加（读码：`HeistPower.BeforeDeath` 加 `GoldReward(wasGoldStolenBack)`；`SwipePower.BeforeDeath` 的 `RunState.AddCard` 只登记回跑局、不进牌组，同时加 `SpecialCardReward`，领取时 `CardPileCmd.Add(…, Deck)`）。所以与 `Hook.AfterCombatEnd` 时的真游戏牌组比只用 `deck.end`（第八轮前误用 `deck.end + returnedByThiefDeath`，整局冒烟 19 场因此误报）。领取那一步走 `CardPileCmd.Add`，**会**触发「牌进牌组」的遗物（LuckyFysh 等，`AfterCardChangedPiles` 是跑局级钩子）——但那是战后段，不在内核口径里，见第 5 节清单的连锁行。
4. **盗贼逃走时那张牌就丢了**（两边一致）。`removed` 的原因 `stolenBySwipe` 是按「场上出现过盗贼跳蚤、这张牌组牌离开牌组且不在任何牌堆」判断的。
5. **遗物跨战计数有未追踪的。** 内核状态里没有那个键时，`persistentFields[].end` 是 null。本轮 21 条里遇到的：LastingCandy.CombatRewardsSeen、WingedBoots.TimesUsed、PaelsWing.RewardsSacrificed、SilverCrucible 两项、Byrdpip.Skin（都是战斗外或外观用的），以及 TeaOfDiscourtesy.CombatsLeft（旧的宿主请求在补充抓取之前生成，没带这个键）。外壳不要拿 null 当 0。
6. **几件遗物的内核键名与原版字段名不同**（按上游抓取器的映射）：HappyFlower / Pendulum 的 `_turnCounter`（原版 `TurnsSeen`）、PollinousCore 的 `_handsSeen`（原版 `TurnsSeen`）、SwordOfStone 的 `_eliteVictories`（原版 `ElitesDefeated`）、两种茶具的 `_isArmed`（原版 `GainEnergyInNextCombat`）、WongosMysteryTicket 的 `_gaveRelics`（原版 `GaveRelic`）、FishingRod / ToyBox 的 `<CombatsSeen>k__BackingField`、PaelsTooth 的 `_removedCards`（原版 `SerializableCards`，形状也不同）。摘要的 `property` 写原版名、`kernelKey` 写内核键。
7. **「战斗中生成」只看「这一栏的药水是不是这场战斗里加进来的」。** 开战就有的药水用掉后又生成同种的一瓶，算生成。战斗外拿到的药水（开战前）不算。真游戏一侧按实例判断，口径相同。
8. **按实例的成长在 `deck.changes[].fieldChanges` 里**，`intDelta` 是这场的增量。内核私有字段里还有原版没有的派生键（如 `GeneticAlgorithm._increase`），比较时以原版同名字段为准。定价里的 `growthCentiPerCardInstance` 仍然只是占位（求解器按类别算成长）。
9. **`postCombatPending` 只是提示**，不是预测值：条件写 `null` 的由原版判断；连锁只追了一层（加牌 → LuckyFysh 等，LuckyFysh → DragonFruit）。真正的战后结果以原版回放为准。
10. **策略键 `allowRngPotions`**：常驻句柄目前只认旧名 `allowRandomCards`（见第 7 节第 3 条）。
11. **不认识的 ID**：单步出口给 `errorCode = "UnknownId"`；常驻句柄与宿主入口目前仍按原来的「不支持」回报（`resident.rs`、`host_wire.rs` 没动），要区分请调 `sts2_combat_rs::import_error_codes`。社区原局里模组遗物被原版换成的 `RELIC.DEPRECATED_RELIC` 属于这一类（恢复导出时已去掉，见 `KNOWN-ISSUES.md`）。
12. **池核对只告警、不拒绝。** `poolMissing` 是正常的（未解锁）；`poolExtra` / `poolOrder` 出现时随机生成的结果可能与真游戏不同，建议外壳把这场标成「低可信」。
13. **摘要不进 `host_v1` 的终局快照。** `HostTerminalSnapshotDto.outstandingStolenResource` 仍是 0（它的口径是「还被活着的敌人拿着的偷窃」，与 `recoverableOnVictory` 不同；`host_wire.rs` 本轮没动）。
14. **回放工具的输入**：偷窃根没有宿主请求时缺地图坐标，新生成怪物的随机数会与真游戏不同（第 8 节末）。外壳从真游戏直接抓状态时带着坐标，不会有这个问题。

## 10. 复现

```bash
# 内核与出口的定向测试
cargo test --release -j 3 -p sts2-kernel -p sts2-content -p sts2-ffi -p sts2-cli
cargo test --release -j 3 -p sts2-search --lib terminal_ledger
# 搜索结果逐位不变（BASE = 改动前的二进制；ROOTS = 放 10 根的目录）
$BASE bench $ROOTS --policy tools/policy-lab/policies/prod.json --boss-policy tools/policy-lab/policies/prod-boss.json --dop 1 --jobs 2 -o base.json
target/release/sts2 bench $ROOTS --policy tools/policy-lab/policies/prod.json --boss-policy tools/policy-lab/policies/prod-boss.json --dop 1 --jobs 2 -o new.json
target/release/sts2 compare base.json new.json --exact
# 真游戏核对（路线文件：target/replay/routes.json 里挑的 18 条 + 3 条手工求解）
dotnet build tools/lockstep-host/LockstepHost.csproj -c Release
tools/lockstep-host/run.sh ts-replay --replay-routes --routes $PWD/target/terminal-summary/routes.json --bundles $PWD/target/restore/bundles --sts2 $PWD/target/release/sts2 --ignore-file $PWD/tools/lockstep-host/ignore.txt --out $PWD/target/terminal-summary/replay
python3 -I tools/lockstep-host/replay_routes.py report target/terminal-summary/replay/results.jsonl
```
