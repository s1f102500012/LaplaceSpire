# 「战斗正在结束」之后的命令与钩子：原版规则与 Rust 逐处对照（2026-12-01）

分支 `audit/combat-ending-hooks`（起点主线 `eabc15b`）。**只读审计**：本轮只新增这份文档，没有改 Rust / C# 代码，没有编译、跑测试或启动宿主 / 游戏。原版依据是 `sts2-combat-kernel/.local/decompiled/`（v0.114.0 反编译，只读），文中只给类名 / 方法名，不摘录源码。

标注约定：「读码确认」= 两边源码都读到、结论直接成立；「推断」= 读码后对可达性或影响的判断，没有用例或实测验证。

接续：`VERSUS-REJECTS-2026-12-01.md` 第 6 节两条未查项（内容层约 40 处 `add_sync`；`conclude_card_play` 的消耗 / 移出战斗分支）、`FORK-FIXES-ROUND7-2026-12-01.md` 第 1.5 节（牌效果里 32 处「正在结束」判断已核对过，本文不重复）。

## 第八轮处理情况（2026-12-01，`fix/kernel-round8`，见 `FORK-FIXES-ROUND8-2026-12-01.md`）

| # | 处理 |
|---|---|
| 1 `discard_and_draw` | **已修**（批次 A，`1ffe476`）：开头判 `is_over_or_ending_checked`；`silent.rs`、`colorless_special.rs` 的私有副本删掉改调内核版 |
| 2 MakeItSo | **已修**（批次 B，`994a48b`）：改用 `add_and_notify` |
| 3 / 4 `lib.rs` 位图快路径 | **已修**（批次 B，`994a48b`）：两个分支删掉，回落到逐牌分发 |
| 8 玩家生命归零即算正在结束 | **已修**（批次 C，`0b0fb59`）：死亡确认（玩家钩子已停用，或玩家在推迟清理列表里）之后才算；窗口里的监听者列在 ROUND8 文档第 8.1 节。遗留：内核先停用玩家钩子再连带杀 Osty，原版相反（ROUND8 第 8.4 节） |
| 5 / 6 / 7 | 没改（批次 D，按本文建议） |

## 结论

- **原版规则不是一个「置位」的标志**：`CombatManager.IsEnding` 是随时计算的属性——战斗在进行中，且（有待处理的败局，或没有活着的主要敌人且没有「阻止战斗结束」的钩子）。所以最后一个主要敌人的生命一落到 0（`Creature.IsAlive` 只看 `CurrentHp > 0`），哪怕 `Kill` 还没跑，也已经算「正在结束」。原版的跳过分两层：**钩子分发层**（`Hook.IterateCombatHookListeners` 在 `ShouldSkipCombatEffect` 时一个监听者也不给，只有 11 个战斗钩子和全部跑局级钩子例外）和**命令层**（各命令自己判断 `IsEnding` / `IsOverOrEnding` / `ShouldSkipCombatEffect`）。第 1 节列全表。
- **Rust 的两层都与原版对齐得很好**：钩子分发层逐个核对 100 多个分发函数，门控 / 不门控 / 跑局级的归属与原版一致；命令层 28 个原语里只有 **`card::discard_and_draw` 少了判断**。`conclude_card_play` 的 7 个分支 / 步骤全部与原版一致（消耗分支、移出战斗分支在正在结束时的行为都对，见第 2 节）。
- **内容层**：40 处 `add_sync` 逐处看过，**只有 MakeItSo（`regent.rs:1867`）在真正走得到的路径上不一致**；另有 `lib.rs` 里一份只被测试 / 工具入口用到的快路径，其中 RightHandHand 仍是修复前的写法（潜在问题）。不受门控钩子的内容处理臂 167 个全部筛过，没有发现另外的不一致。
- **合计**：查了约 330 处（第 6 节），**不一致 8 处**，其中**确认会带出战斗的 0 处**；1 处（「玩家生命归零即算正在结束」的时机）在死亡被阻止时可能改变战斗进程，进而间接影响终局，归为「可能间接带出（推断）」。其余 7 处只影响牌堆位置、手牌、战斗内计数或战斗内伤害历史，终局摘要比较的字段（生命、最大生命、金币、药水栏、牌组与牌组私有数值、遗物跨战计数、16 条随机数流）都不受影响。
- 这意味着：**目前没有理由担心「正在结束」类差异给终局摘要造成误报或把后续战斗的随机数带偏**；剩下的是逐步对拍 / 终局牌堆比较里会出现的牌堆位置差异，建议一批小改（第 5 节）。

## 1. 原版规则：「正在结束」怎么来、哪些东西会跳过

### 1.1 状态本身（读码确认）

| 属性 / 方法 | 定义 | 出处 |
|---|---|---|
| `IsInProgress` | 回合状态的「进行中」标志；胜利在 `EndCombatInternal` 开头、败局在 `ProcessPendingLoss` 里才置假（都在动作边界之后） | `CombatManager.IsInProgress` / `EndCombatInternal` / `ProcessPendingLoss` |
| `IsEnding` | `IsInProgress` 且（`PendingLoss` 非空，或没有 `IsAlive && IsPrimaryEnemy` 的敌人且 `Hook.ShouldStopCombatFromEnding` 为假） | `CombatManager.IsEnding` → `IsCombatEnding` |
| `IsOverOrEnding` | `IsEnding` 或 `!IsInProgress` | `CombatManager.IsOverOrEnding` |
| `ShouldSkipCombatEffect` | `IsOverOrEnding` 且不在开战设置期（`IsStarting`） | `CombatManager.ShouldSkipCombatEffect` |
| 败局的「正在结束」 | 只有 `CreatureCmd.Kill` 处理完、所有玩家都死时调 `LoseCombat` 置 `PendingLoss` 之后才成立；玩家生命刚归零、`Kill` 还没跑时**不算** | `CreatureCmd.Kill`（`runState.Players.All(IsDead)` 分支）、`CombatManager.LoseCombat` |
| 胜局的「正在结束」 | 最后一个主要敌人 `CurrentHp` 归零的那一刻起（`ApplyDamageResults` 之后、`Kill` 之前已成立） | `Creature.IsAlive`、`IsCombatEnding` |

### 1.2 钩子分发（读码确认，`Hook.cs`）

- **门控**（76 个）：经 `IterateCombatHookListeners`，`ShouldSkipCombatEffect` 时一个监听者也没有。包括全部 Before/After 抽牌、弃牌、消耗、洗牌、生成（`AfterCardGeneratedForCombat`）、进入战斗、格挡、能量、星、能力层数变化、攻击（`BeforeAttack` / `AfterAttack`）、出牌开始（`BeforeCardPlayed`）、回合开始 / 结束、球、箭、召唤、熔铸，以及全部 `Modify*` / `Should*` 战斗查询（`ModifyBlock`、`ModifyEnergyGain`、`ShouldDraw`、`ShouldGainStars`、`ShouldPlay` 等）。
- **不门控、直接取战斗监听者**（11 个）：`AfterCardPlayed`（含同一函数里的 `AfterCardPlayedLate`）、`AfterDamageGiven`、`AfterBlockBroken`、`AfterCreatureAddedToCombat`、`AfterDiedToDoom`、`ModifyKeywordsInCombat`、`ModifyUnblockedDamageTarget`、`ModifyPreBlockDamageTarget`、`ShouldCreatureBeRemovedFromCombatAfterDeath`、`ShouldStopCombatFromEnding`、`ShouldPowerBeRemovedOnDeath`。
- **跑局级**（`runState.IterateHookListeners`，从不门控）：与战斗有关的有 `BeforeDamageReceived`、`AfterDamageReceived`、`AfterCurrentHpChanged`、`BeforeDeath`、`AfterDeath`、`ShouldDie`、`AfterPreventingDeath`、`AfterCardChangedPiles`、`AfterModifyingDamageAmount`、`ModifyHpLost` 系列、`ModifyDamage`（单独实现，同样不门控）、金币与药水的全部钩子。
- 出牌收尾：`CardModel.OnPlayWrapper` 只在 `IsInProgress` 时调 `Hook.AfterCardPlayed`，所以击杀那张牌的 AfterCardPlayed / Late **照常对全部监听者分发**；附魔、苦痛的 `OnPlay` 也不看是否正在结束。

### 1.3 命令 × 正在结束时的行为（读码确认）

| 命令 | 正在结束时 | 出处（判断） |
|---|---|---|
| 移牌进战斗牌堆 | **不移动**，返回失败（不发换牌堆钩子） | `CardPileCmd.Add`（`newPile.IsCombatPile && IsEnding`） |
| 生成牌进战斗 | 仍记一次生成（`History.CardGenerated`），放进牌堆这步因上一条失败；生成钩子门控、空转。只有不在进行中时整体返回 | `CardPileCmd.AddGeneratedCardsToCombat`（`!IsInProgress`） |
| 移出战斗 | **照常移出**（无判断），并发 `AfterCardChangedPiles`（跑局级，不门控）后从状态移除 | `CardPileCmd.RemoveFromCombat` |
| 抽牌 | 开头整体返回；循环中每张前再判一次 | `CardPileCmd.DrawInternal`（`IsOverOrEnding`） |
| 洗牌 | 整体返回（不推进 Shuffle 流）；洗完后发 `AfterShuffle` 前再判 | `CardPileCmd.Shuffle`（`IsOverOrEnding`） |
| 自动打出 / 从抽牌堆自动打出 | 整体返回 | `CardCmd.AutoPlay`、`CardPileCmd.AutoPlayFromDrawPile`（`IsOverOrEnding`） |
| 手动出牌进打出区 | 整体返回 | `CardPileCmd.AddDuringManualCardPlay`（`IsOverOrEnding`） |
| 弃牌（含弃后抽） | **整体返回**（不移牌、不记弃牌、不抽、不自动打出奇巧） | `CardCmd.DiscardAndDraw`（`IsOverOrEnding`；`Discard` 都走它） |
| 消耗 | 整体返回（牌不动、不记消耗、不发钩子） | `CardCmd.Exhaust`（`IsOverOrEnding`） |
| 升级 / 降级 / 去全部升级 | 不做 | `CardCmd.Upgrade` / `Downgrade` / `RemoveAllUpgrades`（`IsEnding`） |
| 变化（含随机变化） | 整体返回空 | `CardCmd.Transform`（`IsEnding`） |
| 施加苦痛 | 返回 | `CardCmd.Afflict`（`IsOverOrEnding`） |
| 选牌（手牌 / 战斗牌堆 / 网格 / 礼包） | 返回空，不弹选择 | `CardSelectCmd.FromHand*`（`IsOverOrEnding`）、`FromCombatPile` / `FromSimpleGrid*` / `FromChooseABundleScreen`（`IsEnding`）；`FromChooseACardScreen` 无判断 |
| 获得 / 失去 / 设置能量 | 不做 | `PlayerCmd.GainEnergy` / `LoseEnergy` / `SetEnergy`（`IsEnding`） |
| 获得 / 失去星 | 不做 | `PlayerCmd.GainStars` / `LoseStars`（`ShouldSkipCombatEffect`）；`SetStars`（`IsEnding`） |
| 金币 | 照常 | `PlayerCmd.GainGold` / `LoseGold`（无判断） |
| 施加能力 / 改层数 | 不做 | `PowerCmd.Apply` / `ModifyAmount`（`IsEnding`） |
| 移除能力 / 递减 / 持续时间递减 | 照常 | `PowerCmd.Remove` / `Decrement` / `TickDownDuration`（无判断） |
| 获得 / 失去格挡 | 不做 | `CreatureCmd.GainBlock` / `LoseBlock`（`IsOverOrEnding`） |
| 回血 | 非玩家不做；玩家照常 | `CreatureCmd.Heal`（`IsEnding && !IsPlayer`） |
| 加 / 减最大生命、设生命 | 照常 | `CreatureCmd.GainMaxHp` / `LoseMaxHp` / `SetCurrentHp`（无判断） |
| 伤害结算 | 照常结算到仍活着的目标；**`History.DamageReceived` 只在 `IsInProgress && !IsEnding` 时记**（所以致死那一下本身也不记）；`AfterBlockBroken`、`AfterDamageGiven`（直接）、`AfterCurrentHpChanged`、`AfterDamageReceived`（跑局级）照常分发 | `CreatureCmd.Damage` |
| 攻击命令 | 开头整体返回；已开始的攻击每一下只打活着的目标，没有目标就停（随机目标只在有候选时掷 CombatTargets） | `AttackCommand.Execute`；`Rng.NextItem`（空集合不推进计数） |
| 击杀 | 照常（`BeforeDeath` / `ShouldDie` / `AfterDeath` 跑局级）；主要敌人死时连带杀全是次要的队友 | `CreatureCmd.Kill` / `KillWithoutCheckingWinCondition` |
| 加生物 | 只看进行中 | `CreatureCmd.Add`（`!IsInProgress`） |
| 球：加槽 / 减槽 / 充能 / 激发 / 被动 | 不做 | `OrbCmd`（`IsOverOrEnding`） |
| 熔铸 | 不做 | `ForgeCmd.Forge`（`IsOverOrEnding`） |
| 召唤（Osty） | 照常（只有音效看 `IsInProgress`；修正钩子门控、空转） | `OstyCmd.Summon` |
| 药水获得 | 照常 | `PotionCmd.TryToProcure`（无判断） |
| 出牌循环 | 多次打出时每次前判，正在结束就停 | `CardModel.OnPlayWrapper`（`IsOverOrEnding`） |
| 出牌结算去向 | 移出战斗（能力牌、复制品）→ `RemoveFromCombat`（照常）；消耗 → `CardCmd.Exhaust`（不做，牌留打出区）；其余（弃牌堆、手牌、抽牌堆顶 / 底）→ `CardPileCmd.Add`（不做，牌留打出区） | `CardModel.OnPlayWrapper` 末段、`GetResultLocationForCardPlay` |
| 出牌后变化（TransformIntoAfterPlay） | `Transform` 返回空，字段**不清**（保持已设） | `OnPlayWrapper` 循环末 |

## 2. `conclude_card_play` 逐分支对照（`sts2-kernel/src/engine.rs:1319`）

| 分支 / 步骤 | Rust | 原版 | 一致 | 依据 |
|---|---|---|---|---|
| 结算到移出战斗（`PileType::None`：能力牌、复制品） | `card_pile::remove`（1336）无判断，照常移出 | `RemoveFromCombat` 无判断，照常移出 | **一致**（移出这件事） | 读码确认 |
| 同上：换牌堆钩子 | `remove`（`card_pile.rs:235`）**不发** `after_card_changed_piles` | 发 `AfterCardChangedPiles`（跑局级，正在结束也发） | 不一致，但**无可观察差异**：Rust 现有监听者只有 BookOfFiveRings、DarkstonePeriapt、LuckyFysh，都只认「进了牌组」；原版里也没有认「打出区 → 无」的监听者（推断，按名字检索） | 见第 4 节 #5 |
| 结算到消耗 | `card_pile::exhaust`（1338），开头 `is_over_or_ending_checked` 返回 | `CardCmd.Exhaust` 开头 `IsOverOrEnding` 返回 | **一致**：牌留打出区，不记消耗、不发钩子 | 读码确认 |
| 结算到弃牌堆 / 手牌 / 抽牌堆顶 / 底 | 1342 `is_ending_checked` 为真时不移动（第七轮前修） | `CardPileCmd.Add` 在 `IsEnding` 时失败 | **一致** | 读码确认 |
| 空手检查 | `check_for_empty_hand`（1349）：进行中、深度 0、手空 → `after_hand_emptied`（门控） | `CheckForEmptyHand`：`IsInProgress` 且深度 0 且手空 → `AfterHandEmptied`（门控） | **一致**（正在结束时都空转） | 读码确认 |
| 出牌后变化 | `try_transform_after_play`（1085–1110）变化失败也把 `transform_into_after_play` 清掉 | 变化失败时字段保持已设 | 不一致，**不可观察**（战斗副本，战斗随即结束） | 第 4 节 #6 |
| 胜负判定时机 | 嵌套 / 自动出牌阶段内不判，留给外层动作边界 | 只在安全点判 | 一致（第六、七轮已核对） | 前轮文档 |

`move_to_result_pile_without_playing`（`engine.rs:834`，不能打出 / 无目标时的去向）里也用 `add_sync`，但它的调用者（`autoplay.rs` 的打出循环、BeatDown 循环）都先判 `is_over_or_ending_checked` 再走到这里，正在结束时到不了；与原版 `CardCmd.AutoPlay` 开头返回等价（读码确认）。

## 3. 内核命令层对照（Rust 原语 × 原版命令）

| Rust 原语（位置） | 判断 | 对应原版 | 一致 |
|---|---|---|---|
| `card_pile::add_sync`（`card_pile.rs:87`） | **无** | `CardPileCmd.Add`（`IsEnding`） | 原语本身不对等；是否出错取决于调用处（第 4 节逐处） |
| `card_pile::add_and_notify`（158 / 165） | `is_ending_checked`，并发换牌堆钩子 | `CardPileCmd.Add` | 一致 |
| `card_pile::remove`（235） | 无 | `RemoveFromCombat`（无） | 移出一致；不发钩子（见上） |
| `card_pile::exhaust`（247 / 253） | `is_over_or_ending_checked` | `CardCmd.Exhaust` | 一致 |
| `card_pile::enter_combat*`（443） | `is_ending_checked` 时不放进牌堆，但 `record_generated` 仍计数 | `AddGeneratedCardsToCombat` + `Add` | 一致 |
| `add_existing_generated_card_to_combat`（505） | `!is_in_progress` 返回 | `AddGeneratedCardsToCombat`（`!IsInProgress`） | 一致 |
| `add_generated_card_to_combat`（514） | 不查进行中（第七轮已记） | 同上 | 正在结束时一致（`is_in_progress` 此时为真）；只在战斗结束后不同 |
| `card_pile::shuffle`（534） | `is_over_or_ending_checked`（在推进 Shuffle 流之前） | `CardPileCmd.Shuffle` | 一致 |
| `card_pile::draw`（620 / 656 / 760） | 开头与每张前 | `DrawInternal` | 一致 |
| `card::discard_and_draw`（`card.rs:508`，`discard_single` / `discard_batch` 都走它） | **无** | `CardCmd.DiscardAndDraw`（`IsOverOrEnding` 整体返回） | **不一致**（第 4 节 #1）。内容层 `silent.rs:173`、`colorless_special.rs:4022` 两份私有副本有判断 |
| `card::upgrade` / `downgrade`（411 / 81） | `is_ending_checked` | `Upgrade` / `Downgrade`（`IsEnding`） | 一致 |
| `card::transform*`（152 / 217 / 270 / 394） | 在战斗中时 `is_over_or_ending_checked` | `Transform`（`IsEnding`） | 一致（进行中时两者等价） |
| `card::afflict`（26） | 战斗牌堆时 `is_over_or_ending_checked` | `Afflict`（`IsOverOrEnding`） | 一致 |
| `card_select::select_cards`（`card_select.rs:46`） | **无** | 各 `CardSelectCmd.From*` 有 | 原语不对等；内容层的选牌助手（`ironclad.rs:428/451/483`、`fool.rs:199`、`necrobinder.rs:547/571`、`regent.rs:439/463`、`colorless_special.rs:3903`）都先判，直接调用的 30 处逐个看过：攻击后再选牌的（SeekerStrike、Scavenge、Headbutt 经助手）都有判断，其余是技能 / 药水 / 回合开始，正在结束时到不了。一致 |
| `card_select::from_hand_for_discard`（28） | `is_over_or_ending_checked` | `FromHandForDiscard` | 一致 |
| `autoplay::*`（78 / 191 / 290） | `is_over_or_ending_checked` | `CardCmd.AutoPlay` | 一致 |
| `gold::gain_energy` / `lose_energy`（30 / 50） | `is_ending_checked` | `GainEnergy` / `LoseEnergy`（`IsEnding`） | 一致 |
| `gold::gain_stars` / `lose_stars`（66–69 / 95） | `is_over_or_ending_checked`，开战期例外 | `ShouldSkipCombatEffect` | 一致 |
| `gold::gain_gold` / `lose_gold` | 无 | 无 | 一致 |
| `block::gain_block` / `lose_block_by`（26 / 119） | `is_over_or_ending_checked` | `GainBlock` / `LoseBlock` | 一致 |
| `power::apply` / `apply_new_with_extension` / `modify_amount`（53 / 95 / 304） | `is_ending_checked` | `PowerCmd.Apply` / `ModifyAmount` | 一致 |
| `power::remove_*` / `tick_down_*` | 无 | 无 | 一致 |
| `creature::heal`（166） | 非玩家且 `is_ending_checked` 时不做 | `Heal` | 一致 |
| `creature::gain_max_hp` / `set_*` | 无 | 无 | 一致 |
| `orb::*`（14 / 29 / 45 / 97 / 117） | `is_over_or_ending_checked` | `OrbCmd` | 一致 |
| `forge::forge`（43） | `is_over_or_ending_checked` | `ForgeCmd.Forge` | 一致 |
| `osty::summon`（13） | 只要求进行中 | `OstyCmd.Summon` | 一致 |
| `AttackBuilder::execute`（`damage.rs:97`） | 开头 `is_over_or_ending_checked` | `AttackCommand.Execute` 开头 | 一致 |
| 伤害历史 `damage_history.push`（`damage.rs:601`、`826`） | **无条件记** | `History.DamageReceived` 只在 `!IsEnding` 时记 | **不一致**（第 4 节 #7） |
| 「正在结束」判断本身 `hooks::is_ending_checked`（`hooks.rs:1624`，缓存路径 1555） | 玩家生命 ≤ 0 立即为真 | 败局只在 `Kill` 后 `LoseCombat` 才为真 | **不一致**（第 4 节 #8） |

钩子分发层（`hooks.rs`）：逐个看了 `dispatch_void_combat_slot` 的 `check_ending` 实参、`skip_combat_hook_mask_checked` / `skip_combat_hook_mask` / `skip_run_combat_hook_mask` 的用法与 `dispatch_void_run_combat_slot`：不门控的只有 `AfterBlockBroken`、`AfterDamageGiven`、`AfterCardPlayed(Late)`、`AfterCreatureAddedToCombat`、`AfterDiedToDoom` 与 `Modify*Target` / `ShouldCreatureBeRemoved…` / `ShouldPowerBeRemovedOnDeath` / `ShouldStopCombatFromEnding` / `ModifyKeywordsInCombat`；跑局级的是 `BeforeDamageReceived`、`AfterDamageReceived`、`AfterCurrentHpChanged`、`Before/AfterDeath`、`ShouldDie`、`AfterCardChangedPiles(Late)`、`ModifyHpLost*`、金币 / 药水钩子；其余全部门控。**与 1.2 节逐项一致**（读码确认）。另外引擎走的 `after_card_played_pausable`（5209）按监听者逐个分发，不经内容层的位图快路径。

## 4. 不一致清单（按「是否带出战斗」排序）

字段口径：终局摘要比较的是生命、最大生命、金币、药水栏、牌组（含私有数值）、遗物跨战计数、16 条随机数流；牌堆归属、手牌、能量、星、战斗内计数**不在摘要里**，只在逐步对拍与宿主的 `livePilesAtEnd` 里出现。

| # | Rust 位置 | 涉及 | 原版行为（出处） | Rust 行为 | 一致 | 体现在哪个字段 | 带出战斗 | 建议改法 | 把握 |
|---|---|---|---|---|---|---|---|---|---|
| 8（第八轮已修） | `sts2-kernel/src/hooks.rs:1624`（`is_ending_checked`）与 1555（缓存路径） | 玩家受致死伤害到 `Kill` 处理完之间的窗口；死亡被阻止（LizardTail、FairyInABottle）时最相关 | 玩家生命归零时还不算正在结束，`Kill` 里所有玩家都死才 `LoseCombat`（`CreatureCmd.Kill`、`IsCombatEnding` 看 `PendingLoss`） | 玩家生命 ≤ 0 立即算正在结束：窗口里的门控钩子空转，`power::apply`、`gain_block`、`gain_energy` 等被跳过（方向：Rust 多跳） | 不一致 | 致死伤害那一下的连带效果（对方 `AfterDamageGiven` 施加的能力、`AfterBlockBroken` 等）；死亡被阻止后战斗继续，可能连带生命 / 随机数 | **可能间接带出**（只在死亡被阻止时；败局本身整局结束） | 败局一侧改成「待处理败局」语义：`resolve_potential_death` 确认玩家真死（没被阻止）后置一个 `pending_loss` 标志，`is_ending_checked` 用它代替 `has_lost`；搜索侧的粗判断可以保留 `has_lost` | 规则差异读码确认；影响面推断（窗口里实际被跳过的监听者没有逐个列全） |
| 1（第八轮已修） | `sts2-kernel/src/commands/card.rs:508`（`discard_and_draw`；`discard_single` / `discard_batch` 经它） | Scrape（`defect.rs:1433`）抽牌途中因抽牌触发的伤害打死最后一个敌人后，弃掉已抽的牌；以及以后任何在攻击后弃牌的调用者 | `CardCmd.DiscardAndDraw` 正在结束时整体返回（`IsOverOrEnding`） | 照常把牌移进弃牌堆、`cards_discarded_this_turn += 1`、发（门控、空转的）弃牌钩子、空手检查 | 不一致 | 牌堆归属 / 手牌数；战斗内计数 | 不带 | 在 `discard_and_draw` 开头加 `is_over_or_ending_checked` 返回；之后 `silent.rs:167`、`colorless_special.rs:4016` 两份私有副本可以删掉改调内核版 | 规则读码确认；可达性推断（现有调用者里只有 Scrape 理论上走得到，概率很低） |
| 2（第八轮已修） | `sts2-content/src/cards/regent.rs:1867` | MakeItSo（AfterCardPlayedLate） | 本回合打完的技能数逢 3 的倍数时 `CardPileCmd.Add(this, Hand)`，正在结束时失败（`MakeItSo.AfterCardPlayedLate`） | `add_sync` 直接移进手牌 | 不一致 | 牌堆归属 / 手牌数 | 不带 | 改用 `card_pile::add_and_notify`（与第七轮 RightHandHand 同法） | 读码确认；可达性：第 3 / 6 / 9 张技能本身（或它触发的钩子）打死最后一个敌人时 |
| 3（第八轮已修） | `sts2-content/src/lib.rs:1073` | MakeItSo 的位图快路径（`dispatch_after_card_played_late_listener_fast`） | 同上 | `add_sync` | 不一致（潜在） | 同上 | 不带 | 同 #2；或删掉这两个快路径分支让它回落到逐牌分发 | 读码确认：只有 `hooks::after_card_played`（非暂停版，引擎不用，只有 `tests/relics_n_z.rs` 调）会走到；引擎路径是 `after_card_played_pausable` → 逐监听者分发 |
| 4（第八轮已修） | `sts2-content/src/lib.rs:1084` | RightHandHand 的位图快路径 | `CardPileCmd.Add(this, Hand)`，正在结束时失败（`RightHandHand.AfterCardPlayedLate`） | `add_sync`（第七轮只改了 `necrobinder.rs` 的逐牌分发，这里还是修复前的写法） | 不一致（潜在） | 同上 | 不带 | 同 #3 | 读码确认（可达性同 #3） |
| 5 | `sts2-kernel/src/commands/card_pile.rs:235`（`remove`；`conclude_card_play` 的移出战斗分支、复制品、`move_to_result_pile_without_playing`） | 能力牌、复制品出牌收尾 | `RemoveFromCombat` 发 `AfterCardChangedPiles`（跑局级，正在结束也发） | 不发换牌堆钩子 | 不一致（与正在结束无关，平时也一样） | 目前无（监听者都只认进牌组） | 不带 | 暂不改；以后新增认「离开战斗牌堆」的监听者时再补 | 规则读码确认；「无可观察差异」是推断 |
| 6 | `sts2-kernel/src/engine.rs:1106–1108`（`try_transform_after_play`） | 设了 TransformIntoAfterPlay 的牌在致死后 | 变化返回空，字段保持已设 | 字段清掉 | 不一致 | 无（战斗副本，战斗随即结束） | 不带 | 不改 | 读码确认 |
| 7 | `sts2-kernel/src/commands/damage.rs:601`、`826` | 致死那一下与之后的伤害记录 | `History.DamageReceived` 在 `IsEnding` 时不记，致死那一下本身也不记 | 无条件记进 `damage_history` | 不一致 | 战斗内伤害历史（不在摘要、也不在导出状态里：`snapshot.rs` 只导入不导出） | 不带 | 两处 push 前加 `!is_ending_checked`（注意要在扣血之后判断，才能把致死那一下也排除）；读者只有 GangUp、Regent 的熔铸计数、EmotionChip、Ironclad 的两个计数，都在致死之前或回合开始读，所以优先级最低 | 规则读码确认；「不可观察」推断 |

### 4.1 内容层 40 处 `add_sync` 逐处结论

一致的 36 处按理由分组（都是读码确认；「到不了」指正在结束时走不到这一行）：

| 理由 | 位置（`sts2-content/src/…`） |
|---|---|
| 攻击之后先判 `is_over_or_ending_checked` 直接返回，原版对应的 `Add` 也只会失败、不推进随机数 | `cards/defect.rs:372` AllForOne |
| 攻击 / 格挡之后经选牌：选牌助手或本地判断在正在结束时返回空 / 直接返回，原版 `FromCombatPile` 同样返回空 | `cards/ironclad.rs:944` Headbutt、`cards/defect.rs:1030` Hologram、`cards/fool.rs:1415` WahKi、`cards/colorless_special.rs:2689` ThinkingAhead |
| 选完之后的续行（选择是在未结束时发起的，发起到续行之间不会进入正在结束） | `cards/defect.rs:1779` Hologram、`cards/fool.rs:1535` LockedIn、`1541` WahKi、`1562` KiChant、`cards/ironclad.rs:1463` Headbutt、`cards/necrobinder.rs:1976` Dredge / Graveblast、`cards/regent.rs:1660` CosmicIndifference / Glimmer / PhotonCut、`1705` Tutor、`cards/colorless_special.rs:2929` ThinkingAhead、`3853` 多张牌的「选进手牌」、`potions/mod.rs:593` DropletOfPrecognition、`614` LiquidMemories、`powers/batch_n_z.rs:2848` Stratagem、`powers/batch_a_m.rs:4913` ForegoneConclusion |
| 技能 / 药水，移牌之前没有能打死敌人的步骤（出牌开始时战斗不可能已在正在结束） | `cards/defect.rs:1336` Reboot、`cards/fool.rs:754 / 779` KiChant、`868` LockedIn、`cards/colorless_special.rs:691` Anointed、`cards/regent.rs:1555` SummonForth、`potions/mod.rs:990` BottledPotential |
| 门控钩子（AfterShuffle、AfterArrowShot、BeforeHandDraw、BeforeSideTurnStart、AfterPlayerTurnStart 等），正在结束时监听者不被调用，两边都不跑 | `powers/batch_n_z.rs:2693` Stratagem、`powers/batch_a_m.rs:974` Aggression、`3197` ForegoneConclusion、`cards/fool.rs:1668` Bounce、`1773` WhistlingArrows、`cards/colorless_special.rs:3099` Bolas / ThrummingHatchet、`relics/batch_n_z.rs:1917` PowerCell、`relics/batch_a_m.rs:2805` JeweledMask |
| 私有弃牌副本，开头已判 `is_over_or_ending_checked` | `cards/silent.rs:187`、`cards/colorless_special.rs:4037` |
| BeatDown 的「不能打出」去向：循环开头先判正在结束再走到这里 | `cards/colorless_special.rs:3986` |

不一致的 4 处：`cards/regent.rs:1867`（#2）、`lib.rs:1073`（#3）、`lib.rs:1084`（#4），以及内核侧 `card.rs:528`（#1，`discard_and_draw` 里的 `add_sync`）。

### 4.2 不受门控钩子里的内容处理臂

用脚本从 `sts2-content` 抽出处理 AfterCardPlayed(Late)、AfterDamageGiven、AfterBlockBroken、Before/AfterDeath、AfterDamageReceived、AfterCurrentHpChanged、AfterCardChangedPiles、ShouldDie / AfterPreventingDeath、AfterDiedToDoom、AfterCreatureAddedToCombat、AfterGoldGained、药水钩子、BeforeDamageReceived 的全部分支：**167 个**，其中 119 个含移牌 / 随机数 / 计数 / 生成 / 能量等操作。因为分发层与命令层都已对齐，一个处理臂只在三种情况下会与原版不同：(i) 用了不带判断的原语（`add_sync`、`discard_and_draw`、`remove`）；(ii) 绕过命令直接改状态；(iii) 自己多加了原版没有的结束判断。逐类结论：

- (i)：只有 MakeItSo / RightHandHand（上表 #2–#4）。
- (ii)：直接写的都是计数 / 私有字段，原版同样不判结束就写，Rust 也照写，一致。重点核对了会带出战斗的：Nunchaku（`relics/mod.rs:557`，计数照加，能量经 `gain_energy` 判断）、IronClub（`relics/batch_a_m.rs:2761`，计数照加，抽牌只在进行中）、TuningFork（`relics/batch_n_z.rs:3141`）、PenNib（BeforeCardPlayed，出牌开始时）、ShowOffPower（`powers/batch_n_z.rs:5461`，牌与牌组版本的私有数值，原版 `ShowOffPower.AfterDeath` 同样照加）——与原版一致。
- 正在结束时会推进随机数流的：SerpentFormPower（5339）、HauntPower（`batch_a_m.rs:3583`）、Kusarigama（`relics/batch_a_m.rs:2890`）都从「可命中的敌人」里掷 CombatTargets，正在结束时候选为空，两边的 `NextItem` 都不推进；TunePower（6797）、MummifiedHand（`relics/mod.rs:866` → batch）照常掷 CombatCardSelection，原版同样照掷；CalamityPower（`batch_a_m.rs:1496`）照常掷 CombatCardGeneration 并记生成，原版同样。一致。
- (iii)：本文新看的非牌效果里 30 处结束判断（ArtOfWar、BeatingRemnant、BrilliantScarf、ConductorsBaton、IronClub、MummifiedHand、MusicBox、GamblingChip、WhisperingEarring、NinjaScroll、RedSkull、ReptileTrinket、SelfFormingClay、BeltBuckle、DoomPower、DampenPower 两处、StockPower、SurprisePower 两处、自动后出牌阶段能力等）都是 `is_in_progress`（= 原版 `IsInProgress`）或与原版对应命令自身的判断等价，**没有多跳**。牌效果里的 32 处由第七轮核对过。

### 4.3 牌效果「攻击之后」的扫描

另用脚本扫了所有牌 / 药水效果里「攻击之后还有移牌、随机数、计数、生成、金币、最大生命、牌组改动」的分支：27 个。逐个看过，与原版逐条比了 Uproar、Cinder、Thrash、DrainPower、Scrape、AllForOne、Headbutt、Feed、HandOfGreed 的原版 `OnPlay`：随机数的推进时机（原版在攻击后不判结束就掷 CombatCardSelection，Rust 同样）与后续命令的跳过方式都一致；Feed / HandOfGreed / TheHunt / TheScythe 的成长在致死时本来就该发生，两边都不判结束。没有新的不一致。

## 5. 优先级与修复批次建议

没有确认会带出战斗的条目，所以批次按「逐步对拍里会不会出现」与改动风险排：

| 批次 | 内容 | 方式 | 测试建议 |
|---|---|---|---|
| A（公共改动，一处解决） | #1 `discard_and_draw` 开头加 `is_over_or_ending_checked` | 内核一行；同时把 `silent.rs` / `colorless_special.rs` 的私有副本改调内核版（行为不变，只删重复） | 一条单元测试：构造正在结束的状态调 `discard_batch`，断言牌不动、计数不变 |
| B（逐处，同一类写法） | #2 MakeItSo、#3 / #4 两个快路径分支 | `add_sync` → `add_and_notify`；快路径也可以直接删掉这两个分支 | 仿第七轮 `killing_blow_leaves_card_in_play_and_right_hand_hand_in_discard`，用技能致死 + MakeItSo 在弃牌堆；再用 `hooks::after_card_played` 直调一次覆盖快路径 |
| C（语义改动，需要单独评估） | #8 败局「正在结束」的时机 | 引入待处理败局标志，`is_ending_checked` 不再看 `has_lost`；会改变玩家致死那一下的连带效果，搜索侧要确认粗判断仍可用 | 构造带 LizardTail 的玩家被致死、对方有 AfterDamageGiven 施加能力的用例；改完后跑一次全量回归（按惯例合并后统一跑） |
| D（可不改） | #5 `remove` 不发换牌堆钩子、#6 变化字段、#7 伤害历史 | #7 若要改，两处 push 前判断（在扣血之后判） | — |

一处公共改动能不能把 `add_sync` 一并解决：**不建议**把判断塞进 `add_sync` 本身。它也被开战设置、洗牌后的重排、出牌开始移进打出区、生成牌入场（已先判）等路径使用，其中一部分原版走的不是 `CardPileCmd.Add`（如 `AddDuringManualCardPlay`、`AddInternal`），统一加判断会改错这些路径。剩下要改的只有 3 处，逐处改成 `add_and_notify` 更稳。

## 6. 查了多少处

| 范围 | 数量 | 不一致 |
|---|---|---|
| 原版命令与钩子分发规则（第 1 节表） | 约 40 项 | — |
| Rust 钩子分发函数逐个归类（`hooks.rs`） | 约 110 个 | 0 |
| 内核命令原语（第 3 节表） | 28 个 | 3（#1、#7、#8；`add_sync` / `select_cards` 原语不对等但归到调用处） |
| `conclude_card_play` 分支 / 步骤 | 7 | 2（#5、#6，都不可观察） |
| 内容层 `add_sync` | 40 处 | 3（#2–#4）+ 内核 1 处（归入 #1） |
| 不受门控钩子的内容处理臂 | 167 个（其中 119 个含敏感操作，约 25 个与原版逐条对读） | 0（新增） |
| 牌效果攻击后的敏感操作 | 27 个分支（9 个与原版逐条对读） | 0 |
| 非牌效果里 Rust 自己的结束判断 | 约 30 处 | 0 |
| 合计 | 约 330 处 | **8**（确认带出战斗 0；可能间接带出 1） |

## 7. 没读到或没把握的地方

- **#8 的影响面**：只确认了规则差异（Rust 在玩家生命归零时就算正在结束）。窗口里具体会被跳过的监听者（对方的 AfterDamageGiven、双方的 AfterBlockBroken、玩家死亡相关的 BeforeDeath / ShouldDie 里调的命令）没有逐个列全；带 LizardTail / FairyInABottle 时战斗会继续，这时才可能改变后续进程。
- **敌方回合里的「正在结束」**：玩家在敌方回合靠荆棘 / 反伤打死最后一个敌人后，剩下敌人的招式与回合结束各步怎么停，本文只看了命令层（生成状态牌、施加能力都会被跳过），没有逐个核对回合循环与怪物招式代码（第六轮改过回合循环）。
- **次要敌人还活着的正在结束**：主要敌人全死、但有不与之同队的次要敌人活着的遭遇里，攻击 / 随机目标会打到次要敌人。本文按两边都「只打活着的、可命中的目标」判一致，没有找具体遭遇验证。
- **原版里认「离开战斗牌堆」的 `AfterCardChangedPiles` 监听者**：#5 判为不可观察是按 Rust 现有 3 个监听者与原版类名检索推断的，没有逐个读原版全部覆写。
- **多人相关**（`GiveToAnotherPlayer`、`HandlePlayerDeath` 的设能量 / 星为 0）不在单人内核的范围内，没有核对。
- 本轮没有编译、没有跑测试、没有回放；所有「一致」都是读码结论。
