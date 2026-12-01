# 第九轮规则修复：整局正式验收的 4 类对不上（2026-12-01）

分支 `fix/kernel-round9`（起点主线 `96101a2`）。来源：整局外壳正式验收（6 个角色 × 20 个种子、进阶 10，共 120 局 1865 场战斗，终局一致率 99.68%）对不上的 6 场，分 4 类。原版依据是 v0.114.0 反编译（只读），文中只给类名 / 方法名。

标注约定：「实测」是本轮运行的输出；「读码」是读两边源码确认的；「推断」是没有验证的判断。本轮没有运行任何宿主（对拍器的路线回放只吃社区对局包或规格场景，不能直接吃整局外壳抓的根，见第 0 节），真游戏一侧只用战斗日志里已有的记录。

## 结论

| 条目 | 结果 | 依据 | 提交 |
|---|---|---|---|
| 甲 1 余烬附魔的牌费用两边不同（NECROBINDER-ACCEPT-10 第 21 场，回放选牌映射失败） | **已修（内核）**：根因不是余烬与苦难 HEXED 的叠加，而是 DampenPower 降级后内核没有重放附魔的 `OnEnchant` | 读码 + step-host 定位 + 单测 + 重放 | `9642dfc` |
| 甲 2 TUNNELER_WEAK 的 CombatCardSelection 差 1（FOOL-ACCEPT-09 第 8 场） | **已修（内核）**：Simpleton 在战斗正在结束时内核提前跳出，少挑一次牌 | 读码 + step-host 逐步计数 + 单测 + 重放 | `003f31a` |
| 甲 3 AXEBOTS_NORMAL 真游戏已结束而内核没结束（REGENT-ACCEPT-15 第 19 场） | **定性为外壳问题**（与第八轮甲 4 同一机制）：外壳压了选牌器，回合开始 TyrannyPower 的选择不再「暂停」，消耗在 FurnacePower 锻造之前做完，锻造因此新建了一把君王之剑；内核按正式游戏（界面选择）的次序 | 读码 + 改次序实测复现 | 无内核改动；外壳建议见第 3 节 |
| 甲 4 MYSTERIOUS_KNIGHT 事件战 `thiefReturnedCards` 对不上（3 场） | **已修（比较口径）**：真游戏那一项把事件 TheLanternKey 开战前放进房间的 LANTERN_KEY 特殊卡牌奖励也算成了「小偷还回的牌」；内核记账没错 | 读码 | `a71c0a6` |

## 0. 真游戏一侧为什么没有实测

对拍器的路线回放（`--replay-routes`）真游戏一侧要用社区对局包恢复到第 1 回合，场景回放（`--replay-scenario-routes`）只能重建随机 / 规格场景；整局外壳抓的根是跑局中途的状态（带地图坐标、牌组、遗物计数），两个入口都不能直接吃。整局外壳本身要从种子重跑整局才能走到这一场，而且另一个任务正在改它。所以本轮按协调者的退路：只用战斗日志里已有的真游戏记录（终局摘要差异、选牌映射失败的报错、`executed` 步数、`at_combat_end`）加读原版代码定位，内核一侧用 `sts2 step-host` 在复现材料的 `root.json` + `route.json` 上逐步重放。没有运行任何宿主，没有存档比对的结果可报。

## 1. 甲 1：余烬（TezcatarasEmber）的牌经 DampenPower 降级再还原后费用变回 1

- **现象（日志）**：第 3 幕 KNIGHTS_ELITE，路线第 13 步（SNAP 选手牌）要选 `STRIKE_NECROBINDER+1`，内核认为它 1 费（附魔余烬 1、苦难 HEXED 2、永恒），真游戏同一张牌 0 费，选牌映射失败。真游戏随后重解，这一场仍胜（终局生命两边都是 36）。
- **定位（实测）**：逐步重放，这张牌（柄 46）的 `baseEnergyCost` 第 0–10 步都是 0，第 11 步（结束回合）变成 1，HEXED 早在第 6 步就挂上、当时并没有改费用。第 11 步里 MAGI_KNIGHT 的回合给玩家施加了 DampenPower（DAMPEN_MOVE，降级所有已升级的牌），MAGI_KNIGHT 在同一步里死亡，DampenPower 随施放者全死而移除、升级还原。
- **原版（读码）**：
  - `TezcatarasEmber.OnEnchant`：`EnergyCost.UpgradeBy(-GetWithModifiers(None))`（基础费用归零，绝对型本地修正夹到新费用）+ 加永恒。
  - `CardModel.DowngradeInternal`：`EnergyCost.ResetForDowngrade()`（基础费用回到规范费用）、关键词重建为「规范 ∪ 外加 − 外减」、需要时再升回，然后 **`Enchantment?.ModifyCard()`**（→ `OnEnchant()`）与 `Affliction?.AfterApplied()`。所以余烬牌降级后费用仍是 0；之后 `CardCmd.Upgrade` 还原升级，打击升级不改费用，仍是 0。
  - 苦难 `Hexed` 与 `HexPower` 都不碰费用（只给虚无、进出战斗时挂 / 清苦难）。
- **内核原来**：`card::downgrade_unchecked_not_ending` 只把 `base_energy_cost` 重置成规范费用，不重放附魔，余烬牌降级后变成 1 费，还原升级后仍是 1 费。
- **改法**：`sts2-kernel/src/commands/card.rs` 降级末尾加 `reapply_enchantment_after_downgrade`：附魔是余烬时按 `UpgradeBy` 的写法把基础费用归零（X 费不动），费用确实下降时把三个临时覆盖字段与扩展里的绝对型本地修正夹到 0（与内核 `upgrade_unchecked_not_ending` 降费时同一口径）。
- **同类排查（读码，全部附魔与苦难）**：
  - 覆写 `OnEnchant` 的附魔只有 5 个：TezcatarasEmber（改费用 + 加永恒）、Goopy（加消耗）、RoyallyApproved（加固有、保留）、Steady（加保留）、SoulsPower（`CardCmd.RemoveKeyword` 去消耗）。后四个只改关键词：附魔时非升级途中的 `AddKeyword` / `RemoveKeyword` 记进「外加 / 外减」，降级重建时已经保留，内核不必重放。会改费用的只有余烬。
  - 其余改费用的附魔不走 `OnEnchant`：SlumberingEssence（回合结束 `AddUntilPlayed(-1)`）、Slither（抽到时 `SetThisCombat(随机)`），都是本地修正，降级不清（`ResetForDowngrade` 只动基础费用），内核的降级也不动本地修正，一致。
  - 苦难：没有一个覆写 `AfterApplied`（`AfflictionModel.AfterApplied` 是空实现），也没有一个改费用。
  - 内核里调降级的只有 DampenPower（原版 `CardCmd.RemoveAllUpgrades` → `DowngradeInternal(CurrentUpgradeLevel)`），原版其他降级入口在战斗内没有调用者（读码）。
  - 与本回合临时改费的关系：`UpgradeBy` 只改基础费用、夹绝对型修正，不清本回合 / 直到打出的覆盖；内核同样只夹不清。
- **测试**：`sts2-content/tests/powers_a_m.rs::dampen_downgrade_reapplies_tezcataras_ember_cost`（升级过的余烬打击与普通打击：DampenPower 降级后余烬牌基础费用 0、普通牌 1；移除后余烬牌升级 1、实际费用 0）。修复前实测失败（`left: 1, right: 0`），修复后通过。
- **重放（实测）**：修复后整条 17 步路线交给 `step-host`：第 11 步起手牌里柄 46 是 `E0`，第 13 步 SNAP 的候选与真游戏报错里的 `E0` 一致；整条路线 `CombatEnded` 胜。真游戏一侧在第 13 步之后改走了重解路线，之后没有逐步记录可比。

## 2. 甲 2：Simpleton 在战斗正在结束时少挑一次牌

- **现象（日志）**：终局摘要 `rngRun` 的 CombatCardSelection：Rust 22（+9）、真游戏 23（+10），结局与其余各项一致。
- **定位（实测）**：逐步重放取每步的 CombatCardSelection 计数：开战 13，只在结束回合时增长（第 15、18 步 +1，第 21、26、29 步 +2，第 33 步 +1）。增长从玩家拿到 SimpletonPower（第 14 步打出 WAH_CHO）开始，层数 1 时每回合 +1、2 层后每回合 +2；最后一次结束回合（第 33 步）只 +1：Simpleton 第 1 张自动打出把 TUNNELER 打死，内核跳出了循环。差的就是这一次。
- **原版（读码）**：`SimpletonPower.AfterAutoPostPlayPhaseEntered` 按层数循环，每轮从手牌按费用取最低一组、`CombatCardSelection.NextItem` 挑一张、`CardCmd.AutoPlay`；循环本身**不判**战斗是否正在结束，`AutoPlay` 开头 `IsOverOrEnding || 持有者已死` 才直接返回，所以第 2 轮照样消耗随机数（`Rng.NextItem` 只在列表为空时不消耗）。StampedePower 同样写法。`Hook.AfterAutoPostPlayPhaseEntered` 也只在迭代开始时看一次 `ShouldSkipCombatEffect`，某个监听者把战斗打完后，其余监听者照常被调用。
- **内核原来**：`run_auto_post_play_power` 每轮开头遇到「正在结束 / 玩家已死」就 `break`；`hooks::continue_after_auto_post_play_phase_entered` 在监听者之间遇到正在结束就返回。
- **改法**：
  - `sts2-content/src/powers/batch_n_z.rs::run_auto_post_play_power`：正在结束 / 玩家已死时照常挑牌（消耗随机数），只是不自动打出。
  - `sts2-kernel/src/hooks.rs::continue_after_auto_post_play_phase_entered`：去掉监听者之间的提前返回。这个时点的四个监听者（Simpleton、Stampede、HowlFromBeyond、IAmInvincible）各自的自动打出都已经判了正在结束（`autoplay::play_cards_core`），去掉后只多出「挑牌消耗随机数」这一种效果，与原版一致。
- **同类排查（读码）**：原版 `AfterAutoPostPlayPhaseEntered` 的覆写只有上面四个；会消耗随机数的只有 Simpleton、Stampede。别的「循环里每轮挑牌、再自动打出」的写法（如 `AutoPlayFromDrawPile` 的 Random 位置）开头就判正在结束并整体返回，与内核一致。
- **测试**：`sts2-content/tests/powers_n_z.rs::simpleton_keeps_consuming_selection_rng_after_combat_ends`（Simpleton 2 层、敌人 5 血、手里 3 张打击：结束回合后战斗胜利、CombatCardSelection +2）。修复前实测失败（+1），修复后通过。
- **重放（实测）**：修复后整条 33 步路线：`CombatEnded`，终局摘要 CombatCardSelection 13 → 23（+10），与真游戏一致。

## 3. 甲 3：AXEBOTS_NORMAL 真游戏在第 56 步结束、内核没结束（外壳问题）

- **现象（日志）**：路线 59 步；真游戏执行到第 56 步（SOVEREIGN_BLADE 打最后一个 AXEBOT）报 `Victory`，`live_outcome` 是 `Victory` 而不是 `EndedWithoutOutcome`，即不是第八轮甲 5 那类「这一步里结束、找不到玩家」的收尾问题；内核这一步后 AXEBOT 剩 4 血，走到第 59 步才胜。两边战斗结束时玩家生命都是 24。
- **定位（实测）**：内核第 56 步打出的是柄 63 的君王之剑（15 伤害），柄 55 那把（67 伤害）在第 43 步结束回合时被 TyrannyPower 的回合开始选择消耗掉了。第 43 步的回合开始里两个效果：FurnacePower（`AfterSideTurnStart`，锻造 5）与 TyrannyPower（`AfterPlayerTurnStart`，从手牌选 1 张消耗）。内核先锻造（剑 55：57 → 62）、再消耗剑 55，第 49 步回合开始锻造时手里没有未消耗的剑，新建一把（10 + 5 = 15）。
- **原版（读码）**：`CombatManager.StartTurn` 对每个玩家 `SetupPlayerTurn`（抽牌 → `AfterPlayerTurnStart`），用 `WaitForPauseOrCompletionWithoutAssigningTask` 等它完成**或暂停**，然后才发 `AfterSideTurnStart`。`CardSelectCmd.FromHand` 在选牌器栈为空时（正式游戏、界面选择）先 `SignalPlayerChoiceBegun`，任务暂停 → Furnace 先锻造 → 选择完成后才消耗：就是内核的次序。外壳回放时用 `CardSelectorStack.PushSelector` 压了 `RouteCardSelector`，`FromHand` 拿到选牌器就不发暂停信号、同步选完，消耗在 `SetupPlayerTurn` 里就做完，Furnace 后锻造：剑 55 已消耗 → 第 43 步就新建剑 63（15），第 49 步再锻造 → 20，第 56 步 20 伤害打死剩 19 血的 AXEBOT。与第八轮甲 4（ENTROPY_POWER 与 CROSSBOW）同一机制。
- **实测验证**：临时让内核在 `AfterPlayerTurnStart` 要选择时不先跑 `AfterSideTurnStart`（模拟「不暂停」），同一份根、同一条路线（第 49 步的 Tyranny 选择按身份改成同一张 ULTIMATE_STRIKE，外壳本来就按身份映射）：第 43 步新建剑 63（15）、第 49 步 20，第 55 步后 AXEBOT 19 血，**第 56 步 `CombatEnded` 胜、玩家 24 血**，与真游戏完全一致；改回后是原来的结果。临时改动没有提交。
- **处理**：内核不改（不改 `tools/laplace-host/`）。建议外壳侧：
  1. 回放时不对「回合开始的选择」压玩家选牌器（`PushSelector`），改走 `FromHand` 的 `ShouldSelectLocalCard` → `CardSelectorStack.LocalSelector` 分支，让 `ReserveChoiceId` + `SignalPlayerChoiceBegun` 照常发生；要确认离线宿主里 `HookPlayerChoiceContext` 的暂停信号能被 `WaitForPauseOrCompletionWithoutAssigningTask` 接住（选牌器同步返回时可能在等待者看到暂停前就已完成），这是对拍器选牌机制的改动，需要单独验证。
  2. 做不到时，至少把「回合开始有选择、同回合 `AfterSideTurnStart` / 球的回合开始效果会看见或改变选择结果」的场次单列成外壳已知差异（比较时标记，不计入内核不一致）。可以在外壳里检测：回合开始的选择窗口的来源是 `AfterPlayerTurnStart` / `BeforeHandDraw` 的监听者，且同回合存在 `AfterSideTurnStart` 监听者（Furnace、Crossbow、各种回合开始能力）。
  - **复现办法**：`target/laplace-host/accept-a10/logs/repro/REGENT-ACCEPT-15-Standard-A10_c019-seg0-terminal/` 的 `root.json` + `route.json` 前 56 步交给 `sts2 step-host`；要看外壳次序，在 `sts2-kernel/src/engine.rs::run_after_player_turn_start` 里让 `!side_turn_start_done` 分支不执行（只做实验），并把第 49 步的选择改成 ULTIMATE_STRIKE 在候选里的下标。
- **顺带**：内核的回合开始选择请求是在跑 `AfterSideTurnStart` 之前建的（`known-issues.md`「回合开始的手牌选择里看不到同一回合 AfterSideTurnStart 给的牌」）；这一场正式游戏次序下锻造没有新建剑（剑 55 还没消耗），选项不受影响。

## 4. 甲 4：MYSTERIOUS_KNIGHT 事件战的 `thiefReturnedCards`（比较口径）

- **现象（日志）**：三场都是 `Rust [] 真游戏 [LANTERN_KEY+0]`，结局胜。
- **原版（读码）**：事件 `TheLanternKey` 选「战斗」时 `new SpecialCardReward(CreateCard<LanternKey>())` 作为额外奖励传给 `EnterCombatWithoutExitingEvent<MysteriousKnightEventEncounter>`，开战前就在房间 `ExtraRewards` 里；遭遇战只有 MysteriousKnight 一个怪，没有 SwipePower。原版构造 `SpecialCardReward` 的只有两处：这个事件、`SwipePower.BeforeDeath`（小偷死亡还牌）；后者另调 `SetCustomDescriptionEncounterSource(ThievingHopperWeak)`，存档恢复（`Reward.FromSerializable`）也会还原这个来源。
- **结论**：内核记账没错（没有小偷，`returnedByThiefDeath` 为空）。是第八轮新加的比较把房间里所有 `SpecialCardReward` 都算成「还回的牌」。
- **改法**：`tools/lockstep-host/RouteReplay.cs::LiveTerminalExtra` 只收描述来源是 `ThievingHopperWeak` 的 `SpecialCardReward`（反射读 `_customDescriptionEncounterSourceId`）。整局外壳编译时链接 `tools/lockstep-host/*.cs`、调用同一个 `LiveTerminalExtra`，所以外壳的比较一起改正，`tools/laplace-host/` 没动。
- **验证**：`dotnet build tools/lockstep-host/LockstepHost.csproj -c Release` 编译通过（实测）；三场没有重跑（需要整局外壳），按读码这三场的真游戏一项会变成 `[]`、与内核一致。THIEVING_HOPPER_WEAK 那类真正还牌的场次，原版奖励带这个来源，比较不受影响（读码）。

## 5. 统一回归时值得看的

- 甲 2 改了 `AfterAutoPostPlayPhaseEntered` 监听者之间的提前返回，影响所有带 Simpleton / Stampede 的局面（主要是 CombatCardSelection 计数在战斗最后一回合多消耗）；搜索里同一回合的分支不受影响（战斗已结束）。
- 甲 1 只在 DampenPower 降级带余烬的牌时有差别。
- 甲 4 的比较口径改动要看：事件战带特殊卡牌奖励的场次（TheLanternKey）不再报 `thiefReturnedCards`；THIEVING_HOPPER_WEAK 场次照旧比。
- 甲 3 不会因本轮改变；外壳改选牌机制之前，REGENT 带 Furnace + Tyranny（以及第八轮的 Entropy + Crossbow）这类场次仍可能报「真游戏已结束而内核未结束」或选牌 / 生成结果不同。
