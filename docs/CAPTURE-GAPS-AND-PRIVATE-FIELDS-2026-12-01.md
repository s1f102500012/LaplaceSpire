# 锁步对拍：抓取缺口补齐与私有字段差异逐类核实（2026-12-01）

分支 `tool/capture-gaps`（起点主线 `1096d5c`，内核含第五轮修复）。只改了 `tools/lockstep-host/`（新增 `CaptureSupplement.cs`、`CompareNormalizer.cs`、`LockstepCompareExtras.cs`、`LockstepTerminal.cs`、`PaelsEyeScenarios.cs`、`RelicFieldScenarios.cs`，改 `RustLockstepFuzzer.cs`、`RestoreRunner.cs`、`README.md`）、`tools/lockstep_diffs.py` 与文档；内核只改了 `sts2-content/src/relics/batch_n_z.rs` 里 PumpkinCandle 的私有字段键名（第 E 节，协调者追加授权）；没有改其余内核文件、`sts2-cli`、`TargetedScenarios.cs`、`LockstepCoverage.cs`、`PickMapping.cs`、上游副本。

标注约定同前几轮：「实测」是本轮运行的输出；「读码」是读两边源码确认的；原版真值用自己的话转述，不摘录源码。

## 结论

- **抓取缺口**：上游抓取器抛「不支持」的两类都在宿主里补上了（`CaptureSupplement.cs`，只在上游抛出之后才走，能抓的步与原来逐字相同）：
  1. FatGremlin 逃走后原版把状态机清成 null，上游判「缺状态机」——补成 `monster: null`，比较层对 Rust 侧逃走的怪物同样去掉 monster 段（规则 `escaped-monster-no-state`，扰动探针通过）；
  2. NotYet / Slimed / Bodyguard 等牌叠了多层「本回合」星费（BulletTime 的 SetToFreeThisTurn 叠在别的同类层上），上游只收一层——折成最后一层，就是内核唯一的槽位 `temporaryStarCostOverrideThisTurn` 的表示；v0.114.0 里星费只会被设成 0，折叠无损，补充时还逐张核对折叠后的星费与原版 `CurrentStarCost` 相同。
  3. `q001-q02` 的 `RELIC.DEPRECATED_RELIC`：原版占位遗物，无任何效果；恢复导出时去掉（内核缺这个 ID，记进已知问题「接口约定」）。
  4. 追加（第 E 节）：抓取器不写的遗物私有字段 `PumpkinCandle._kindleCount` 等 5 项每次抓取后补上；PumpkinCandle 的 Rust 键名改成原版字段名（`8aa0bc1`，内核唯一的改动），定向场景里南瓜蜡烛的能量发散 8 → 0。
- **现在比不到的步**：千场同 10 批（1008 场 25538 步）里，跳过 17 → **0**；「只比结局」1000 → 仍 1003 步只比结局，但其中真游戏胜利的 611 步新增了终局状态比较（在 `Hook.AfterCombatEnd` 入口抓，判据：玩家生命 / 最大生命 / 金币 / 药水，611 步全部一致），剩下 392 步是败北（357 + EventDefeat 26，战斗结束时原版不进 `AfterCombatEnd`）和 9 步终局抓取本身不支持（Toolbox 8、spawnedEnemyHandles 1）。另有 3 场因 C# HotKernel 与真游戏状态戳不一致提前结束（上游主线自检，不是 Rust 的问题，见 A 节表）。
- **私有字段与记账层差异**：千场同 10 批，比较层原来报 **未分层 46 类 / 2365 类步、记账层 36 类 / 8094 类步**；加了 22 条归一化 / 精确忽略规则后（第 B 节表），剩下的都是**真错，4 个**（都记进 `KNOWN-ISSUES.md`「未修复」，内核未改）；没有「仍未解释」的类。最后一批（high-risk 4026 前 100 场，与基线 `cg0-hr-4026-a` 同一动作序列）：未分层 **26 类 / 457 类步 → 0**，记账层 **26 类 / 1554 类步 → 5 类 / 105 类步（2 场，就是真错 2 与 4）**，实质层 0、发散 0、胜负不一致 0、跳过 0。
- **查出的真错 4 个**（新记入已知问题）：
  1. **PaperPhrog 对 Osty 的攻击也加易伤倍率**（原版只认玩家本人的攻击）——会改变伤害；
  2. **卡牌格挡记录漏掉「无力 + 招式」的格挡**（Entrench 一类），UnmovablePower 据此多翻倍——会改变格挡；
  3. **从抽牌堆自动打出的牌在打出区里算费用**，VoidForm 让 `energy_value` 变 0，`zeroCostAttacksStartedThisTurn` 多计（第五轮没归因的 F26）；
  4. **牌导致的减最大生命连带失血缺来源与 Move 标志**（Brightest Flame 等经 `lose_max_hp`），影响不确定。
  另外终局比较实测到已知问题「is_in_progress 置假时机」的一例（Jackpot 致死后原版仍生成 3 张牌），已补进那一条的来源。
- **PaelsEye 专项**：7 个模板 × 6 个角色共 42 场、807 步全部做了比较，**所有层 0 差异**；32 场真的触发了额外回合（不出牌结束 → 手牌被消耗 → 额外回合；WhisperingEarring 让触发推迟到第 3 回合；HistoryCourse / WhisperingEarring 的自动打出不算出牌），10 场全程没触发。`paels-eye-eligible` 扰动探针 336 次（翻转 Rust 输入里的资格字段再跑，「对齐」与「R_k」两种方式各 168 次）输出全部相同。
- **扰动探针**：千场同 10 批里 16 条带扰动的规则共 1145 次，**0 次失败**；小样复跑（第 C 节）与 PaelsEye 专项另计。

## A. 抓取缺口

### A.1 各类为什么不支持、内核有没有表示

| 类 | 千场次数 | 上游为什么抛 | 原版状态 | 内核表示 | 做法 |
|---|---|---|---|---|---|
| `live_monster_state_unmapped@creatures[FAT_GREMLIN]` | 11 | 抓取器要求「没脱离或还活着」的怪物必须有状态机 | FatGremlin 的 FLEE_MOVE 调 `CreatureCmd.Escape` → `CombatManager.RemoveCreature` → `ResetStateMachine`，状态机变 null；生物仍在 `EscapedCreatures`、仍活着（读码） | Rust 逃走只把生物放进 `escapedHandles`、置 `isDetached`，monster 段留着（`act3_shared.rs`） | 抓取时临时塞一个新生成的状态机、抓完立即还原为 null，那只生物的 monster 段整段改成 null；比较层把 Rust 侧逃走生物的 monster 也置 null（等价规则 `escaped-monster-no-state`） |
| `live_card_cost_unsupported@cards[NOT_YET/SLIMED/BODYGUARD].starCost` | 9 | 抓取器只收一层「本回合」星费（`ClearsWhenTurnEnds && ClearsWhenCardIsPlayed`），多层就抛 | 多个效果各加一层 `TemporaryCardCost.ThisTurn(0)`（BulletTime 的 SetToFreeThisTurn 等）；`CurrentStarCost` 取最后一层，打出 / 回合末所有本回合层一起清（读码） | 一个槽位 `temp_star_cost_override_this_turn`，后写覆盖（`cards/mod.rs`、`ordering.rs`） | 折成最后一层；逐张核对按内核取值规则算出的星费与原版 `CurrentStarCost` 相同，非 0 的「直到打出 / 本场」层（内核只有免费标志）判为缺表示、补充失败（本轮没遇到） |
| `RELIC.DEPRECATED_RELIC`（恢复语料 `q001-q02`） | 1 根 | 不是抓取器抛，是内核导入报 `unsupported Relic` | 存档里认不出的遗物被换成 `DeprecatedRelic`，只覆写稀有度与可堆叠、无钩子（读码） | 没有这个 ID | `RestoreRunner` 导出根与宿主请求时去掉（遗物相对次序不变）；记进已知问题「接口约定」 |

补充抓取的改写只在 `finally` 里还原，抓取是同步的，不经过游戏的动作队列；改写前后各抓一次的存档 / mods / CombatSolver 目录清单每批都无差异（`run.sh`）。

### A.2 重跑当初抓取失败的场次

| 场次（千场批次） | 千场 | 现在（`cg1-*`，同批同种子） | 比较结果 |
|---|---|---|---|
| `hr-4026-a` f93（NotYet，2 步） | S_k / S_k+1 抓取失败 | 49 步全部比较，2 步用了补充（星费叠层） | 全程一致（三层都没有差异） |
| `hr-4026-b` f107（Slimed，5 步） | 抓取失败、5 步跳过 | 34 步全部比较，5 步用了补充 | 实质层 0；记账层露出 X 费牌 Skewer 的本地费用修正差异，归为忽略（规则 `x-cost-local-modifiers`，之后复跑清零） |
| `sweep-7001-b` f136（FatGremlin）、f172（Bodyguard） | 抓取失败 | 26 / 35 步全部比较，4 / 2 步用了补充（含 AscendersBane、DefendNecrobinder、JackOfAllTrades 的星费叠层） | 三层都没有差异 |
| `syn-4026` f38、`all-7003` f29（FatGremlin） | 抓取失败 | 18 / 7 步全部比较，各 2 步用了补充 | 三层都没有差异（逃走怪物的 monster 段经 `escaped-monster-no-state` 后一致） |
| `tgt2-5001` f27（FatGremlin，定向批次） | 抓取失败 | 没重跑（定向批次依赖整批覆盖历史） | — |
| `q001-q02` | 导入失败 | 见 A.4 | — |

千场里这些步现在全部能比。

### A.3 「没比到」的出口表

| 出口 | 位置 | 千场（cov-* 全部 14 批） | 千场同 10 批（`cg0-*`，本轮基线） | 现在（`cg1-*`，同 10 批） |
|---|---|---|---|---|
| S_k / S_k+1 抓取失败 | `TryCaptureState` / `CompareStep` | 20 | 17 | **0**（补充 22 次） |
| 选牌未支持：HotKernel 选牌已用完 | 旧选牌路径 | 12 | 0（选牌映射已修） | 0 |
| 选牌映射失败 / 真游戏没有对应窗口 / 窗口过多 | `RunRustWithChoices` | 0 | 0 | 0 |
| Rust 执行报错（Unleash 不可打出） | `RunRustWithChoices` | 1 | 0（后续轮次已修） | 0 |
| S_k 手牌与真游戏不一致等动作映射跳过 | `BuildRustAction` | 0 | 0 | 0 |
| diff-state 调用失败 | `CompareStep` | 0 | 0 | 0 |
| 只比结局（战斗在本步结束） | `CompareStep` | 1106 | 1000 | 1003，其中 **611 步做了终局状态比较**（结果 0 处不一致），败北 383 步、终局抓取不支持 9 步仍只比结局 |
| 整场提前结束：HotKernel 与真游戏状态戳不一致 | 主线自检 | 11 | 3 | 3（上游 C# 侧，之后的步没有执行） |
| 整场提前结束：真游戏拒绝出牌（无友方目标的牌） | 主线异常 | 11（定向批次） | 0 | 0 |
| 开局即结束 | 主线 | 2 | 2 | 2 |

千场同 10 批里终局比较之外的 1003 − 611 = 392 步，是本次唯一还只比结局的出口；败北时原版不进 `AfterCombatEnd`，要抓终局状态得另找挂点（局限）。

### A.4 `q001-q02`

见第 D.3 节：去掉 DEPRECATED_RELIC 后内核导入与求解都成功。

## B. 私有字段与记账层差异逐类结论

### B.1 方法

1. **差异明细**：对拍器新写 `diffs.jsonl`（每处差异的路径与两边的值），`tools/lockstep_diffs.py summary` 按类汇总（步数、场数、前几种「Rust 值 / 真游戏值」组合、出现的动作）。千场同 10 批的基线 `cg0-*` 与加规则后的 `cg1-*` 都是完整 1008 场（协调者改要求之前已经跑完；之后只按类挑场复跑，见第 C 节）。
2. **比较前的归一化 / 精确忽略**（`CompareNormalizer.cs`）：在调 `diff-state` 之前改 R_{k+1} 与 S_{k+1} 的副本，不影响连走。三种：等价（把 Rust 的表示换算成抓取器口径，只用 Rust 自己的值）、口径（真游戏一侧是派生 / 哨兵值，Rust 按同一口径换算）、忽略（只在写明的精确条件下删字段）。换算后仍不同的照常报出。
3. **扰动探针**（`--probe-norm N`）：对能写出「等价的另一种表示」的规则，在真实请求上把 Rust 输入里那一项换掉（或翻转声称不被读取的字段）再跑一次，两份输出过同一归一化后必须完全相同：「对齐」方式扰动对齐状态、重放对齐后全部动作（字段在整段前缀里被读就会暴露）；「R_k」方式扰动 Rust 本步前的状态、只跑本步。这是「读码认为等价」之外的实测依据。
4. 去掉规则后仍不同的，逐类读两边源码定性：真错记进已知问题，内核不改。

### B.2 逐类结论表

「千场同 10 批」列是基线 `cg0-*` 里这一类出现的步数（同组多个类取最大）；「规则后」是 `cg1-*`（16 条规则）或之后小样复跑（全部 22 条）里剩下的步数。规则全名与条件在 `CompareNormalizer.cs` 源码里，探针次数是 `cg1-*` 的。

| 组 | 类（代表） | 基线步 | 规则后 | 结论 | 依据 | 规则 / 探针 |
|---|---|---|---|---|---|---|
| F01 | `relics[*].privateFields.PaelsEye._eligibleForExtraTurn` | 212 | 0 | 等价：Rust 的值是最近一次「提前结束前」钩子算出的本回合资格，只在同一回合结束流程里紧接着的 ShouldTakeExtraTurnEarly 读；抓取器导出 `!used && wasPart` | 读码（两边钩子次序：原版 `Hook.BeforeSideTurnEnd` 的 Early 段 → … → `SwitchFromPlayerToEnemySide` 的 `ShouldTakeExtraTurn`；Rust 同序）+ 探针 170 次 + 专项 42 场 | `paels-eye-eligible`：Rust 值 := `!_usedThisCombat && _wasOwnerPartOfLastPlayerTurn` |
| F07 | `player.orbs[*].rawEvokeValue` / `rawPassiveValue` | 49 | 0 | 等价：Rust 新球不写原始值，读取点按原版初值取（DarkOrb 引爆 6、GlassOrb 被动 4） | `orbs_enchantments_afflictions.rs` 的 `unwrap_or` + 探针 184 次 | `orb-raw-default` |
| F16/F27 | `AutomationPower._cardsLeft`、`CacophonyPower._cardsLeft` | 9 | 0 | 等价：Rust 缺省 10 / 33 | `batch_a_m.rs` 读取缺省 + 探针 23 次 | `power-cards-left-default` |
| F09 | `Rampage._damage`、`Claw._damage/_increase`、`KinglyPunch._damage`、`Thrash._damage` | 14 | 0 | 等价：Rust 只在改过后才写，读取方缺省（10；3+升级 / 2+升级；升级 ? 10 : 8；4+2×升级）与抓取器导出的动态变量当前值相同 | 各读取函数 + 探针 12 次 | `card-private-defaults` |
| F14 | `relics[*].privateFields.PenNib._attacksPlayed` | 32 | 0 | 等价：原版 setter 对 10 取模，Rust 不取模、按 10 的倍数触发 | 读码 + 探针 220 次（Rust 计数 +10） | `pen-nib-mod10` |
| F08 | `TwoTailedRat._starterMoveIndex`（私有 / 设定） | 44 | 0 | 等价：同一个值放的位置不同，Rust 读取两处都查 | `act1.rs` + 探针 36 次（挪位置） | `two-tailed-rat-starter-slot` |
| F06 | `setupFields.Axebot._stockAmount` | 38 | 0 | 等价：设定字段是重生传参的副本，私有字段两边一致 | `act3_shared.rs` + 探针 36 次（删副本） | `axebot-setup-copy`（只在两份同值时删设定那份） |
| F17 | `ToricToughnessPower.<StoredBlock>k__BackingField.*` | 8 | 0 | 等价：Rust 存小数、抓取器存整数，读取兼容 | 探针 18 次 | `toric-stored-block-int`（只换整数值的 Decimal） |
| F12 | `Fetch._finishedRound/_finishedSide/_finishedTurnNumbers` | 24 | 0 | 口径：抓取器不是本回合就导出哨兵（-1 / 0 / 空），Rust 保留旧记录、判定只看是否等于当前 | `necrobinder.rs` `fetch_has_been_played_this_turn` + 探针 72 次（换成另一份过期记录） | `fetch-not-this-turn-sentinel`（含 Rust 没有记录的情形） |
| F04 + actorEvents | `ChainsOfBindingPower._cardsAfflictedThisTurn`、`semanticHistory.actorEvents*`（BoundAfflicted） | 101 + 122 | 0 | 等价：Rust 每次束缚记一条 BoundAfflicted 事件、按本回合事件数判断；抓取器不导出这种事件，改导出能力上的计数（Rust 导入时据此补事件）。**`semanticHistory.actorEvents` 的 257 步（千场）就是这一组**，基线 10 批里没有别的事件种类出现差异 | `card.rs`、`batch_a_m.rs`、`snapshot.rs synthesize_chains_of_binding_events` | `chains-of-binding-events`（无扰动：Rust 导入会自己补事件） |
| F05/F11/F15 | `CeremonialBeast._isInSecondPhase/_isStunnedByPlowRemoval`、`ThievingHopper._isHovering`、`Tunneler._isStunned` | 108 | 0 | 忽略：Rust 只写不读（grep 只有写入），抓取器从不导出 | grep + 探针 268 次（翻转值） | `monster-write-only-fields`（只在真游戏侧没有这一项时删 Rust 那项） |
| F13 | `Bombardment._hasReplayed` | 17 | 0 | 忽略：原版 v0.114.0 的 Bombardment 没有这个字段（每回合从消耗堆自动打出），抓取器派生，内核不读 | 读码 + 探针 104 次 | `bombardment-has-replayed`（两边都删这一个键） |
| F10 | `spawnedEnemyHandles[*]` | 5 | 0 | 等价：原版只读来计数（逃跑比例、图鉴），内核只追加不读 | 读码 | `spawned-enemies-as-set`（按 combatId 排序） |
| 新 | 逃走怪物的 `creatures.*.monster` | （补充抓取后才出现，PaelsEye 专项 3 场实质发散） | 0 | 等价：原版状态机已销毁 | 见 A.1 + 探针 10 次 | `escaped-monster-no-state` |
| F24/新 | `damageHistory[*].cardSourceHandle`、`cloneOfHandle`、`HistoryCourse._lastAttack`、`SwipePower.<StolenCard>`、`NightmarePower._selectedCard`、`DampenPower._downgraded` 里的牌柄 | 323（cardSourceHandle）等 | 0 | 等价（有损）：指向已离开战斗牌堆的牌——Rust 导出过滤掉这种牌（悬空）或导出了但不在牌堆，抓取器写成牌堆外的牌；两边都只说明「已离开牌堆」 | `snapshot.rs export_live_state` 过滤 `removed_from_state` | `off-pile-card-refs`：两边的这种牌柄都换成 -77，**不再比被引用牌的 ID** |
| damageHistory 其余字段 | `damageHistory[*].intendedHpLoss/unblockedDamage/receiver…` | 289 | 见下 | 大部分是多重集排序错位：一条不同（多为上一行的牌柄），排序后整体错位、满屏差异 | 读码（canonical 排序比较） | `damage-history-cancel-equal`：先按同口径成对消去相同条目，只留真不同的；之后剩下的就是 PaperPhrog 真错 |
| 新 | `player.*[*].localEnergyModifiers*`（X 费牌 Skewer、MultiCast、Brace、Volley） | 17 | 0 | 忽略：原版 X 费牌的全部取值入口都在套本地修正之前返回，`HasLocalModifiers` 只给费用上色；原版照样记修正，Rust 不记 | `CardEnergyCost` / `CardCostHelper` 读码；实际费用两边一致（实测） | `x-cost-local-modifiers`（只对 `costsXEnergy=true` 的牌） |
| E 类 | `player.*[*].floorAddedToDeck` | 432 | 0 | 忽略：原版战斗里没有读者（只给跑局历史），复制出的牌照抄原牌；Rust 战斗中新建的牌不写，规则内核不读（只有搜索打包器用） | 读码 | `card-floor-added-null`（只在 Rust 为 null、真游戏不为 null、同牌堆同位置同 ID 时两边删） |
| 真错 | `damageHistory[*].intendedHpLoss`（Rust 22 / 真游戏 19） | 1 场 | 1 场 | **真错：PaperPhrog 对 Osty 攻击生效** | 读码 + 复现包 | 已知问题 |
| 真错 | `semanticHistory.cardBlockGains*` | 15 | 3 场 | **真错：Unpowered | Move 的卡牌格挡不记**（Unmovable 读它） | 读码 | 已知问题 |
| 真错 | `player.counters.zeroCostAttacksStartedThisTurn` | 千场 1 步 | 1 步 | **真错：从抽牌堆自动打出的牌在打出区里算费用** | 读码 + 复现包 | 已知问题 |
| 真错 | `damageHistory[*].dealerCreatureHandle/cardSourceHandle/props`（成对消去后剩一条：Rust 无来源、无 Move） | 1 场 | 1 场（25 步） | **真错：`lose_max_hp` 连带失血缺来源与 Move** | 读码 + 复现包 | 已知问题 |

规则总数 22（等价 14、口径 1、忽略 7，含 `chains-of-binding-events`、`off-pile-card-refs`、`damage-history-cancel-equal` 等 6 条没有扰动的规则）。

### B.3 有损的规则（最需要人看的）

- **`off-pile-card-refs`**：把「指向已离开战斗牌堆的牌」的引用两边都换成同一个哨兵，**不再比是哪张牌**。Rust 导出时已经查不到那张牌的 ID（悬空），没有别的办法从 R_{k+1} 里恢复；如果 Rust 引用了另一张也已离开牌堆的牌，这条规则会盖住。只在「Rust 那边不在牌堆 ∧ 真游戏那边不在牌堆」时生效，一边在牌堆一边不在仍会报。
- **`card-floor-added-null`**：只对 Rust 为 null 的情形，真游戏有值时删。原版没有战斗读者（读码），所以不影响结算；搜索打包器把它当牌身份，这条规则不保证搜索侧的身份一致。
- **`damage-history-cancel-equal`**：只消去两边完全相同的条目，不改变多重集是否相等。

## C. 小样复跑（按类挑场）

协调者改要求后，每类只挑出现这一类的 1~2 场单独复跑（`--fight-start K --fight-count 1`，23 场，含抓取失败的 5 场；清单 `target/coverage/batches-cg3.txt`，全部 22 条规则、`--probe-norm 10 --repro-book`）。注意：动作由 HotKernel 覆盖引导选择，覆盖统计在一批之内累积，**单场复跑的动作序列与整批里那一场不一定相同**（f128 相同，f89、f53 不同），所以小样只能证明「规则在出现的地方清零、没有新的类」，不能保证复现原来那一步。结果（实测，`cg3-*`）：

- 23 场 690 步，比较 667 步 + 只比结局 23 步，跳过 0，补充抓取 6 次，实质层 0、发散 0、胜负不一致 0；终局比较 14 步，结果 0 处不一致。
- **未分层 0 类；记账层 1 类**：`damageHistory[*].intendedHpLoss`（`all-7003` f128，30 步，Rust 22 / 真游戏 19），就是 PaperPhrog 真错。
- 规则改写过的步：`damage-history-cancel-equal` 625、`off-pile-card-refs` 133、`card-floor-added-null` 95、`x-cost-local-modifiers` 67、`fetch-not-this-turn-sentinel` 50、`card-private-defaults` 18、`spawned-enemies-as-set` 18、`monster-write-only-fields` 16、`paels-eye-eligible` 16、`escaped-monster-no-state` 4。
- 扰动探针 46 次，0 失败。
- 过程中发现并修掉一个对拍器自己的错：探针给两臂做归一化时共用了同一份真游戏状态，两边都改的规则（成对消去）把它改掉了，第一次复跑的探针因此报了一批「失败」（全在 damageHistory，那次结果已作废重跑）；改成每臂用一份新副本后为 0。

## D. PaelsEye 专项、最后一批与 `q001-q02`

### D.1 PaelsEye 专项（`--scenario-set paels-eye`，`cg-paels2`，全部规则）

| 模板 | 构造 | 场 | 触发额外回合的场 | 步 | 差异步 |
|---|---|---|---|---|---|
| unplayable | 整副牌不可打出（伤口、受伤、悔恨、疑虑、腐朽、羞耻、灼伤） | 6 | 6（第 1 回合结束触发，额外回合是第 2 回合） | 95 | 0 |
| unplayable_eot | 同上 + CloakClasp、Orichalcum、StoneCalendar | 6 | 6 | 76 | 0 |
| unplayable_earring | 同上 + WhisperingEarring | 6 | 6（第 1 回合被算作已出牌，第 2 回合结束才触发） | 88 | 0 |
| mixed | 初始牌组 + 灼伤 / 悔恨 / 晕眩 / 虚空 / 伤口 / 腐朽 | 6 | 3 | 141 | 0 |
| mixed_eot | 同上 + CloakClasp、Orichalcum、RunicPyramid | 6 | 5 | 213 | 0 |
| mixed_autoplay | 同上 + HistoryCourse、WhisperingEarring（自动打出） | 6 | 2 | 62 | 0 |
| starter | 初始牌组 + StoneCalendar | 6 | 4 | 132 | 0 |
| 合计 | | 42 | 32 | 807 | **0** |

- 比较覆盖：807 步全部比较（766 状态 + 41 只比结局），三层都 0 差异；回合数（`player.turnNumber`）、`isPlayerExtraTurn`、`roundNumber`、之后的手牌 / 消耗堆 / 生命 / 格挡逐步一致。FatGremlin 逃走的 3 场经补充抓取与 `escaped-monster-no-state` 后也一致（第一次跑时没有这条规则，这 3 场在逃走那一步报了实质发散，见 B.2 表）。
- `paels-eye-eligible` 扰动探针：翻转 Rust 输入里的资格字段，「对齐」方式（重放整段前缀，含所有结束回合）168 次、「R_k」方式 168 次，输出全部相同（另有 `escaped-monster-no-state` 8 次）。这是对「提前结束前钩子总在判断额外回合之前、同一流程里重算」的直接实测：导入时这个值是什么都不影响结果。
- 原版次序（读码）：结束回合时先跑 `Hook.BeforeSideTurnEnd` 的 VeryEarly → Early（PaelsEye 消耗手牌）→ 普通段（CloakClasp、Orichalcum、Regret 等），再做回合末手牌效果（灼伤等此时已被消耗），切换阵营时才问 `ShouldTakeExtraTurn`（Early 先于普通）。Rust 引擎同序。

### D.2 最后一批：high-risk 4026 前 100 场（`cg9-hr-4026-a`，`--probe-norm 20 --repro-book`）

| | 基线 `cg0-hr-4026-a` | 现在 `cg9-hr-4026-a` |
|---|---|---|
| 步 / 比较 / 只比结局 / 跳过 | 3011 / 2909 / 100 / 2 | 3011 / 2911 / 100 / **0**（补充抓取 2 次） |
| 实质层发散 / 映射发散 / 胜负不一致 | 0 / 0 / 0 | 0 / 0 / 0 |
| 未分层：有差异的步 / 类 / 类步 | 355 / 26 / 457 | **0 / 0 / 0** |
| 记账层：有差异的步 / 类 / 类步 | 496 / 26 / 1554 | **40 / 5 / 105** |
| 终局比较（胜利步） | — | 56 步，结果 0 处不一致 |
| 扰动探针 | — | 162 次，0 失败 |

剩下的 5 类：`semanticHistory.cardBlockGains`、`semanticHistory.cardBlockGains[*]`（第 89 场 Entrench，15 步，真错 2）；`damageHistory[*].cardSourceHandle/dealerCreatureHandle/props`（第 69 场 Brightest Flame，25 步，真错 4）。动作序列与基线逐步相同（同种子同批，步数一致）。

### D.3 `q001-q02`

`--restore-bundle <wt-versus 的 bundles> --only Q001-Q02`（实测）：恢复成功、第 1 回合牌堆一致，`root.json` 与 `host-request.json` 都导出了，DEPRECATED_RELIC 已去掉（`result.json` 的 `deprecatedRelicsStripped`）。`sts2 step`（根 + 空动作）导入返回 `Ok`（原来报 `unsupported Relic`）；`sts2 solve-host` 用导出的宿主请求求解成功（胜，终局生命 50/123，第 10 回合结束）。没有改 `corpus/restored/`（语料由协调者决定是否更新）。

## 局限

- 「只比结局」里败北的步仍没有终局状态比较（原版败北不进 `AfterCombatEnd`）；终局比较的判据只取战斗结果（生命、最大生命、金币、药水），终局抓取发生在致死动作的收尾途中，牌堆位置、伤害记录尾项、阶段、死去怪物给的苦痛等是中间态，只计数不作判据。
- 3 场 HotKernel 状态戳不一致的提前结束没有处理（上游 C# 侧；重建 HotKernel 状态再续跑会改变同批后续场的动作选择）。
- 扰动探针只扰动一个字段，证明「这一项换表示不影响结果」，不证明两边的整体实现等价；6 条规则写不出有意义的扰动（成对消去、两边删、按事件补计数等），只有读码依据。
- 单场复跑不保证复现整批里那一场（见第 C 节）；Unmovable 与 VoidForm 两个真错没有构造「改变结算」的实例，只有读码与「记录 / 计数不同」的实测。
- 定向批次 `cov-tgt*` 没有重跑。

## E. 追加：遗物私有字段补抓（PumpkinCandle 等）

遗物覆盖对拍（`docs/RELIC-COVERAGE-2026-12-01.md`，另一任务）发现：PumpkinCandle 的剩余场数，上游抓取器没有分支（导出为空），Rust 又读一个原版不存在的键 `PumpkinCandle.<KindleCount>k__BackingField`，拿到南瓜蜡烛后的前 5 场每回合少 1 能量。

- **补抓**（`CaptureSupplement.AugmentRelicFields`，每次抓取成功后都走，只在缺失时补、不覆盖抓取器的值；对拍、补充抓取、终局抓取、恢复导出的根与宿主请求都用）：`PumpkinCandle._kindleCount`、`BoneTea._combatsLeft`、`EmberTea._combatsLeft`、`TeaOfDiscourtesy._combatsLeft`、`Girya._timesLifted`。字段名逐个对照原版类（都是 `private int`）；后四项 Rust 的键名本来就与原版一致（`relics/batch_a_m.rs`、`batch_n_z.rs`），只是以前一直按缺省值算（BoneTea 1、EmberTea 5、TeaOfDiscourtesy 1、Girya 0）。只读：按 `player.Relics` 次序与抓取结果逐个配对并核对 relicId，反射读字段值，不写游戏状态，不用 Harmony。
- **Rust 键名**（只改 `sts2-content/src/relics/`）：`PumpkinCandle.<KindleCount>k__BackingField` → `PumpkinCandle._kindleCount`，提交 `8aa0bc1`，测试 `pumpkin_candle_reads_original_kindle_count_field`（改前失败、改后通过；`relics_n_z` 全部 7 条通过，原有测试的键名同步改了）。
- **没补的**：清单里其余几项（FurCoat 的幕与标记坐标只在开战时用；FishingRod、ToyBox、WongosMysteryTicket、SilverCrucible、PaelsTooth 的计数在战斗外；PenNib 的双倍伤害记录、Toolbox 的待选候选只在出牌或选择途中非空，步边界为空）在步边界的抓取里不起作用，没补；若别的项目用抓取的状态让 Rust 自己开下一场战斗，开战类几项还要补。
- **定向场景**（`--scenario-set relic-fields`，`RelicFieldScenarios.cs`，6 场：PumpkinCandle `_kindleCount` = 3 / 1，三种茶 `_combatsLeft` = 2，Girya `_timesLifted` = 2，开战前用上游 `RelicSpecs` 设值）：

| | 只补抓（Rust 键名未改，`cg-rf-before`） | 补抓 + 改键名（`cg-rf-after`） |
|---|---|---|
| PumpkinCandle 两场 | 每次结束回合 `player.energy` 发散，共 8 次（真游戏 4、Rust 3） | **0** |
| 茶 ×3、Girya | 0 | 0 |
| 三层差异 / 跳过 / 胜负不一致 | 实质 8 步 / 0 / 0 | **0 / 0 / 0**（扰动探针通过） |

- **Harmony 补丁只读核对**（遗物任务踩过 `__args` 写回 `out` 参数的坑）：本轮唯一的 Harmony 补丁是终局比较的 `Hook.AfterCombatEnd` 前缀，无参数、不注入 `__args`，目标方法也没有 `out` 参数。PaelsEye 专项 42 场开补丁（`cg-ro-on`）与关补丁（`--no-terminal`，`cg-ro-off`）各跑一次：807 步的（场、步、回合、动作、实体、真游戏结局、比较状态、差异类）序列逐项相同（哈希一致；`steps.jsonl` 本身因多了终局字段不逐字节相同）。
