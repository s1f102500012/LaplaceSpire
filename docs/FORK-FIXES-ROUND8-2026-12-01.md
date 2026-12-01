# 第八轮规则修复：整局冒烟的 5 类对不上与「战斗正在结束」审计（2026-12-01）

分支 `fix/kernel-round8`（起点主线 `f8c18de`）。来源两份：整局冒烟 `LAPLACE-RUN-SMOKE-2026-12-01.md` 第 3.3 节的 5 类共 35 场对不上，只读审计 `COMBAT-ENDING-AUDIT-2026-12-01.md` 第 5 节的批次 A / B / C。原版依据是 v0.114.0 反编译（只读），文中只给类名 / 方法名。

标注约定：「实测」是本轮运行的输出；「读码」是读两边源码确认的；「推断」是没有验证的判断。

## 结论

| 条目 | 结果 | 依据 | 提交 |
|---|---|---|---|
| 甲 1 偷牌返还（19 场） | **已修（比较口径）**：还回的牌按「战后奖励才回来」比，不并进终局牌组 | 读码 + 重跑 | `25eb1f8` |
| 甲 2 PenNib 计数（11 场） | **已修**：按原版存 `value % 10` | 读码 + 单测 + 重跑 | `01293a7` |
| 甲 3 BOMBARDMENT 没自动打出（1 场） | **已修（内核）**：根因是 Enthralled 拦了自动打出，与 `8d38239` 无关 | 读码 + 加日志定位 + 单测 + 重跑 | `7fa927f` |
| 甲 4 ENTROPY_POWER 变化结果不同（1 场） | **定性为非内核问题**：离线宿主压了选牌器，回合开始的选择不再「暂停」，钩子次序与正式游戏不同；内核按正式游戏（有界面选择）的次序 | 读码 + 改次序实测复现 | 无代码改动 |
| 甲 5 BATTLEWORN_DUMMY 提前结束（2 场） | **已修（外壳）**：打死假人的最后一步被冒烟当成「这一步之前就结束了」，Rust 少走一步；计时器与原版一致 | 读码 + step-host 实测 + 重跑 | `33121b8` |
| 乙 A `discard_and_draw` 不判正在结束 | **已修**；两份私有副本改调内核版 | 读码 + 单测 | `1ffe476` |
| 乙 B MakeItSo 与快路径的 `add_sync` | **已修**；快路径两个分支删掉 | 读码 + 单测 | `994a48b` |
| 乙 C 玩家生命归零即算正在结束 | **已修**：等 Kill 处理完才算 | 读码 + 单测 + 全部测试 | `0b0fb59` |

重跑（实测，6 局各单独一次，`target/laplace-smoke-r8/`）：甲 1、2、3、5 涉及的 17 场全部不再报对不上，6 局里没有新增对不上；甲 4 那一局照旧在同一处分歧（预期，见第 4 节）。每次宿主运行前后存档目录 5308 项、mods 目录 503 项、模组用户目录 75 项比对**全部无差异**。

## 1. 甲 1：偷牌返还的口径

- **原版（读码）**：`SwipePower.BeforeDeath` 调 `IRunState.AddCard(StolenCard.DeckVersion, player)`。`RunState.AddCard` 只设 `Owner`、把牌放进跑局的牌集合（`_allCards`）或清掉 `HasBeenRemovedFromState`，**不放进牌组**。同一处还 `new SpecialCardReward(DeckVersion, player)` 加进房间额外奖励；`SpecialCardReward.OnSelect` 才 `CardPileCmd.Add(_card, PileType.Deck)`。所以 `Hook.AfterCombatEnd` 时真游戏牌组里没有这张牌，原来 `deck.end + returnedByThiefDeath` 的比较多一张。冒烟的结论成立。
- **偷金币一侧**：`HeistPower.BeforeDeath` 加 `GoldReward(Amount, wasGoldStolenBack: true)` 额外奖励，同样是奖励界面才发。终局摘要原来就把它记在 `gold.recoverableOnVictory`、不并进 `gold.end`，比较对的是房间 `ExtraRewards` 里的偷回金币奖励之和——口径本来就对，不用改。
- **改法**：
  - `tools/lockstep-host/RouteReplay.cs`：`deck` 只比 `deck.end`；新增比较项 `thiefReturnedCards`：Rust `returnedByThiefDeath` 对房间 `ExtraRewards` 里 `SpecialCardReward._card`（身份键同牌组，只在胜局比，与 `recoverableGold` 同类）。`replay_routes.py` 汇总加这一项；冒烟的 `cmpStats` 加 `thiefReturned`。
  - `sts2-kernel/src/terminal_summary.rs`：`returnedByThiefDeath` 与 `postCombatPending` 里 SwipePower 一项的说明改正。
  - `docs/TERMINAL-SUMMARY-2026-12-01.md` 第 2、3、5 节与第 9 节第 3 条改正。领取那一步走 `CardPileCmd.Add`，**会**触发「牌进牌组」的遗物（`AfterCardChangedPiles` 是跑局级钩子），但那是战后段。
- **测试**：`sts2-ffi/tests/terminal_summary.rs::swipe_card_returned_on_thief_death` 加断言：`deck.end` 不含还回的牌、张数比根少一张，`postCombatPending` 的说明写「领取时才进牌组」。比较口径本身在 C# 里，没有修复前失败的 Rust 单测；验证靠重跑。
- **重跑（实测）**：`SMOKE-IRONCLAD-04` 第 9 场、`SMOKE-DEFECT-07` 第 9 场、`SMOKE-REGENT-07` 第 10 场（THIEVING_HOPPER_WEAK）原来报 `终局:deck`，现在都一致，`thiefReturned` = 1 且 `thiefReturnedCards` 比较通过。

## 2. 甲 2：PenNib 计数

- **原版（读码）**：`PenNib.AttacksPlayed` 的 setter 存 `value % 10`；`NotifyAttackPlayed` 自增后等于 0 就是第 10 次。
- **内核**：三处实现（`relics/mod.rs` 逐遗物分发、`relics/batch_n_z.rs` 批量表、`lib.rs` 出牌前快路径）都只加不取模，判定 `next % 10 == 0`，加倍时机对，导出值是 10、20…。改成触发时存 `next % 10`（批量表直接存 `next % 10`）。
- **同类核对（读码）**：原版取模存的跨战计数：HappyFlower / FakeHappyFlower / Pendulum（`(x+1) % n`）、GalacticDust（`StarsSpent %=`）、JossPaper（`CardsExhausted %=`）、TuningFork（`SkillsPlayed -= 阈值`），内核都已同样存。原版本来累加不取模的：Nunchaku、IronClub、BookOfFiveRings、FishingRod、ToyBox、PaelsWing、LastingCandy，内核同。只在战斗内的 Kunai、Shuriken、OrnamentalFan、LetterOpener 是本回合计数，不在摘要的跨战计数里。
- **顺带发现、没改**：原版 `PenNib.ModifyDamageMultiplicative` 在 `AttackToDouble` 为空时，来源牌不在打出区且 `AttacksPlayed == 9` 也给 2 倍（预览 / 不经出牌的牌伤害）；内核只认记下的那次出牌。没有找到实战中走得到的来源（能力造成的伤害不带来源牌），记在这里。
- **测试**：`terminal_summary::pen_nib_counter_is_stored_mod_10_like_vanilla`（计数 9 时打一张攻击，终局与导出都是 0；修复前是 10，实测失败）。
- **重跑（实测）**：`SMOKE-DEFECT-07` 拿到 PenNib 之后原来 11 场报 `终局:relicCounters`，现在 0 场。注意这一局从第 16 场起求解结果与上一轮不同（路线、展开节点都变了，最后多打了 1 场）：计数取模后搜索里「只差 10 次」的局面会被当成同一个，去重变了（推断，与冒烟文档的推断一致）。

## 3. 甲 3：BOMBARDMENT 回合开始没有自动打出

- **定位（实测）**：把复现材料的路线截到第 12、13 步交给 `step-host`，加临时日志：两回合都分发到 `Bombardment.AfterAutoPrePlayPhaseEnteredEarly`、`autoplay::from_cards` 也调了，不是正在结束；第 3 回合在 `hooks::should_play` 返回假，牌被移回结算牌堆（消耗堆），不掷 CombatTargets。第 3 回合开始抽到了 **ENTHRALLED**（第 2 回合手里没有）。
- **原版（读码）**：`Enthralled.ShouldPlay(card, autoPlayType)`：只有 `autoPlayType == None`（手动出牌）才拦；`CardCmd.AutoPlay` 默认传 `Default`。内核没有打出方式这个参数，Enthralled 用「被打出的牌在不在打出区」猜是不是自动打出；从消耗堆 / 抽牌堆 / 弃牌堆自动打出的牌不在打出区（第七轮 `02b81a7` 起不先移进打出区，照原版），被当成手动出牌拦下。
- **与 `8d38239` 的关系**：没有关系，那次改的目标处理在这一场根本没走到（`should_play` 在选目标之前）。
- **改法**：`HookArgs` 加 `AutoPlayCard(CardHandle)`。内核里调 `hooks::should_play` 的 5 处都是自动打出（`autoplay.rs` 两处、`engine.rs::autoplay_card`、ImitationLearning 的克隆检查、BeatDown），对应原版传 `Default` 的调用，现在发 `AutoPlayCard`；手动出牌的可打出判断 `should_play_unchecked_active`（引擎 `can_play_card` 与搜索的可打出扫描）仍发 `CardOnly`（= `None`），搜索侧代码没动。原版 `ShouldPlay` 覆写共 8 个，只有 Enthralled 看打出方式（ChainsOfBindingPower 的参数名是 `autoPlayType` 但不读）；内核里认参数的 Ringing、Smog、ChainsOfBinding 三处两种变体都认，其余（Sloth、Encore、Normality、VelvetChoker）不读参数。
- **测试**：`cards_regent_necro::regent_bombardment_autoplays_from_exhaust_with_enthralled_in_hand`（修复前实测失败：敌人 82 血不变）。`8d38239` 的场景 `cards_silent::knife_trap_keeps_dead_target_for_remaining_shivs` 照旧通过；Enthralled 拦手动出牌的旧测试 `cards_colorless::playability_and_card_hooks_work_accurately` 照旧通过。
- **重跑（实测）**：整条 22 步路线交给 `step-host` 得 `CombatEnded` 胜（修复前第 22 步 THE_LOST 剩 17 血）；`SMOKE-REGENT-06` 第 19 场不再报对不上。

## 4. 甲 4：ENTROPY_POWER 变化出来的牌不同（非内核问题）

- **现象（实测，四段复现材料都一样）**：回合开始 ENTROPY_POWER 从手牌选 1 张变化，同时 CROSSBOW（遗物，`AfterSideTurnStart` 从角色牌池按 CombatCardGeneration 给一张攻击牌）也要用同一条流。终局 CombatCardGeneration 计数两边相同（61），但两张牌互换了流位置：例如内核 Crossbow 得 ASTRAL_PULSE、变化得 PARRY，真游戏变化得 SEEKING_EDGE、Crossbow 得 BEAT_INTO_SHAPE。
- **原版（读码）**：`CombatManager.StartTurn` 对每个玩家 `SetupPlayerTurn`（抽牌 → `AfterPlayerTurnStart`，EntropyPower 在这里 `CardSelectCmd.FromHand`），用 `WaitForPauseOrCompletionWithoutAssigningTask` 等它**完成或暂停**，然后才发 `AfterSideTurnStart`（Crossbow）。`FromHand` 在 `CardSelectorStack.GetSelector(player)` 为空时（正式游戏、玩家用界面选）先 `SignalPlayerChoiceBegun` → 设置任务暂停 → `AfterSideTurnStart` 先跑（Crossbow 先掷流）→ 选择完成后才变化。选牌器栈上有选牌器时（离线宿主的 `RouteCardSelector` 用 `PushSelector` 压上去）不发暂停信号、同步拿到选择，变化在 `SetupPlayerTurn` 里就做完，Crossbow 后掷。
- **内核**：`engine.rs::run_after_player_turn_start` 在 `AfterPlayerTurnStart` 要选择时先跑 `AfterSideTurnStart` 再返回选择，就是正式游戏（有界面选择）的次序。
- **实测验证**：临时让内核在这里不先跑 `AfterSideTurnStart`（模拟「不暂停」），同一份请求得到 SEEKING_EDGE + BEAT_INTO_SHAPE，与离线宿主完全一致；改回后是 PARRY + ASTRAL_PULSE。临时改动没有提交。
- **变化入口的候选池（读码，全部核对）**：战斗内的随机变化只有 EntropyPower（`CardCmd.TransformToRandom(…, CombatCardGeneration)`）一处；其余 `CardCmd.Transform` 调用者（Charge、PrimalForce、Compact、Guards、Begone、PunchOfJoy、EcstasyPower、Claws 等）都给定替换牌，事件 / 遗物里的随机变化在战斗外。内核唯一入口 `card::transform_to_random` → `card_factory::pick_random_transformation_target`：牌池按牌所属的池（Quest / Event / Ancient / Token 与无色牌走无色池，诅咒、状态各自的池），快照带了 `unlockedCharacterCards` 时用快照次序（导入核对 `poolOrder` 为 0，与静态池同序）；稀有度过滤（原牌不是状态 / 诅咒时只留 Common / Uncommon / Rare）、战斗内 `CanBeGeneratedInCombat`、排除同 ID、`FilterForRun`（多人限定、Blitz）与原版 `GetFilteredTransformationOptions` 一致；抽法 `next_int_range(0, len)` 等价 `Rng.NextItem`（调试构建里有逐次断言）。这一场的候选池两边一致（上面的实测换次序后结果完全吻合）。
- **处理**：内核不改。外壳侧要和正式游戏一致，得让回放在这类选择上走「暂停」路径（不压玩家选牌器，改用 `LocalSelector` 之类，并让 `SignalPlayerChoiceBegun` 的动作队列在离线宿主里能跑通），改动在对拍器的选牌机制里，超出本轮范围，没做。受影响的只是「回合开始的选择」与「同回合 `AfterSideTurnStart` / 球的回合开始效果」用同一条随机数流（或互相看得见对方结果）的场次。
- **顺带发现（读码，没改）**：正式游戏里 `FromHand` 的候选列表是在暂停之后才取的（`SignalPlayerChoiceBegun` 在等任务指派，指派发生在 `AfterSideTurnStart` 与球的回合开始之后），所以 Crossbow 这时给的牌**也在可选范围里**；内核的选择请求在跑 `AfterSideTurnStart` 之前就建好了，Crossbow 的牌不在选项里。这一场选的是第 5 张、Crossbow 的牌在第 6 张，没碰上。要改需要在跑完 `AfterSideTurnStart` 之后重建选项，待真游戏核对后再定。
- **重跑（实测）**：`SMOKE-REGENT-07` 第 24 场（TEST_SUBJECT_BOSS）照旧 `回放:live_map_fail`（预期）。

## 5. 甲 5：BATTLEWORN_DUMMY 事件战提前结束（外壳问题）

- **计时器（读码，按协调者转来的线索先核对）**：`BattleFriendV1.AfterAddedToRoom` 施加 `BattlewornDummyTimeLimitPower` 3 层；能力的 `AfterSideTurnEnd`（持有者在参与者里，即敌方回合结束）层数大于 1 就 `PowerCmd.Decrement`，等于 1 时置 `RanOutOfTime = true` 并 `CreatureCmd.Escape`：第 3 个敌方回合结束时逃走。`RanOutOfTime` 只在这一处置真。内核：施加 3 层，敌方回合结束时大于 1 减 1、等于 1 时记 `_shouldEscape`，同一时点由怪物钩子置 `battleworn_dummy_timed_out` 并逃跑——初值、递减时点、结束时点都一致。复现材料里 Rust 的层数 3 → 2 → 1 与回合对得上（实测）。
- **真正原因（实测）**：冒烟记录是 `goneBeforeStep 6`、`ranOutOfTime=False round=3`、战后生命 51 → 57（燃烧之血 +6，说明是胜利收尾）。把复现材料的**整条** 7 步路线交给 `step-host`：`CombatEnded` 胜，假人 0 血；`SMOKE-NECROBINDER-10` 那场整条 5 步同样胜。即最后一步（打死假人的那张牌）在真游戏里执行了、战斗胜利，事件战（`EnterCombatWithoutExitingEvent`）随即恢复父事件、离开战斗，`RealCombatDriver` 在动作之后找本地玩家时抛 `Local player not found in combat`；冒烟的 catch 分支把它当成「这一步之前战斗就结束了」，Rust 没走这一步。
- **改法**（`tools/laplace-host-spike/SmokeFight.cs`）：catch 里发现战斗已不在进行时，上一步执行完时还在战斗中（否则 `goneAfterStep` 已接住），所以是这一步打完的：这一步计入已执行，Rust 也用这一步的响应比结局；记录键改名 `goneDuringStep`。
- **重跑（实测）**：`SMOKE-IRONCLAD-09` 第 15 场、`SMOKE-NECROBINDER-10` 第 18 场不再报对不上（`EndedWithoutOutcome`，内核 `CombatEnded` 胜，终局摘要比较通过）；`SMOKE-NECROBINDER-10` 照旧通关。
- **剩余风险（推断）**：如果某一步之前遗留的异步收尾在下一步开头才把战斗结束，这个判断会把下一步多算一步；本轮 6 局没有出现。

## 6. 乙 批次 A：`discard_and_draw`

- 原版 `CardCmd.DiscardAndDraw` 开头 `IsOverOrEnding` 就返回。内核 `card::discard_and_draw` 开头加 `is_over_or_ending_checked`。
- `silent.rs`（CalculatedGamble）与 `colorless_special.rs`（WheelOfFortune）的私有副本与内核版逐行相同、只多这个判断，删掉改调内核版；两张牌的现有测试照旧通过。
- 测试：`cards_silent::discard_and_draw_does_nothing_while_combat_is_ending`（修复前实测失败）。

## 7. 乙 批次 B：MakeItSo 与位图快路径

- `regent.rs` MakeItSo 的 `AfterCardPlayedLate` 回手改用 `card_pile::add_and_notify`。
- `lib.rs::dispatch_after_card_played_late_listener_fast` 里 MakeItSo / RightHandHand 两个快路径分支删掉，回落到逐牌分发。这个函数只在直接调 `hooks::after_card_played`（非暂停版）时走到，引擎用 `after_card_played_pausable`（读码）。
- 测试：`cards_regent_necro::make_it_so_stays_put_when_third_skill_ends_combat`（第 3 张技能触发 LetterOpener 打死最后一个敌人）、`make_it_so_and_right_hand_hand_fast_path_respect_combat_ending`（直调快路径），修复前都实测失败。

## 8. 乙 批次 C：玩家生命归零时「正在结束」的时机

### 8.1 原版窗口里还会执行什么（读码）

致死那一下到 `LoseCombat` 置 `PendingLoss` 之间，原版 `IsEnding` 为假（主要敌人还活着），下列监听者照常分发，里面的命令（施加能力、格挡、能量、抽牌、移牌等）照常执行：

| 时点（原版） | 分发 | 内核里会改结果的监听者（按名检索 + 逐个看） |
|---|---|---|
| `CreatureCmd.Damage` 结果循环 | `AfterBlockBroken`（直接取监听者）、`AfterCurrentHpChanged`（跑局级）、`AfterDamageGiven`（直接）；被打死的不发 `AfterDamageReceived` | RedSkull（`AfterCurrentHpChanged`，生命 ≤ 一半给力量 3）、NecroMasteryPower、WuppysLoyaltyPower（`AfterCurrentHpChanged`）；敌方 `AfterDamageGiven` 监听者 |
| `Kill` → `KillWithoutCheckingWinCondition` | `BeforeDeath`、`ShouldDie`（跑局级） | 玩家侧没有带命令的 `BeforeDeath` |
| 死亡被阻止 | `AfterDeath(wasRemovalPrevented)`、`AfterPreventingDeath` | LizardTail（回一半生命，经回血再触发 `AfterCurrentHpChanged` → RedSkull）、FairyInABottle |
| 死亡确认 | `AfterDeath`、移除能力（`AfterRemoved`）、连带杀 Osty、停用玩家钩子、`HandlePlayerDeath` | 敌方 `AfterDeath` 监听者（多数只认敌人死亡）、Osty 的死亡监听者 |
| 回到 `Kill` | 所有玩家都死 → `LoseCombat` | — |

内核原来在玩家生命 ≤ 0 时就算正在结束，这些监听者照样被调用（分发层与原版一样不门控），但里面的命令被跳过、命令引出的门控钩子空转。只在死亡被阻止时会带到后面：例如 RedSkull 在致死那一下已记「给过力量」但力量被跳过，LizardTail 救回到一半生命后不再给，内核比原版少 3 力量。

### 8.2 改法

`hooks.rs` 的 `is_ending_checked` 与缓存路径 `is_ending_checked_cache_ready`：玩家生命 ≤ 0 时，只有「死亡已确认」才算正在结束。确认的标志用现有字段推出，不加新状态：玩家钩子已停用（`resolve_confirmed_death` 的清理里置的，对应原版 `DeactivateHooks`），或玩家在 `deferred_death_cleanup` 里（死在自己攻击途中、清理推迟；原版这时不停用钩子，但照样 `LoseCombat`）。不加新字段是因为搜索侧复用状态缓冲时新字段不会被打包 / 清零，会残留（`sts2-search` 不在本轮改动范围）。动作边界的判负（`check_win_condition` 用 `has_lost`）与搜索侧的粗判断 `is_over_or_ending` 不变。

### 8.3 测试

- `relics_a_m::lethal_hit_window_is_not_ending_before_kill_so_red_skull_strength_survives_lizard_tail`：RedSkull + LizardTail，满血吃致死伤害 → 救回一半生命、力量 3（修复前 0，实测失败）。
- `relics_a_m::player_death_counts_as_ending_only_after_kill_resolves`：生命归零、`Kill` 之前不算正在结束（施加能力生效）；`resolve_potential_death` 之后算，施加能力被跳过，动作边界判负（修复前第一条断言就失败）。
- `cargo test --release -j 3 -p sts2-kernel -p sts2-content -p sts2-ffi`：275 通过、0 失败，现有测试没有一条因此变化（第 10 节）。

### 8.4 没改的

- 内核死亡确认的清理顺序：先移除能力、停用玩家钩子，再连带杀 Osty；原版是先杀 Osty 再停用钩子。所以 Osty 的死亡在内核里已算正在结束、玩家钩子已停用，原版两样都还没有。只影响亡灵契约师已确认败局之后 Osty 死亡监听者里的命令，败局本身不变；没改。

## 9. 同类排查

| 范围 | 查了什么 | 结论 |
|---|---|---|
| 按模存的遗物计数 | 原版 13 个带 `[SavedProperty]` 且用 `%` 的遗物 + TuningFork / PollinousCore | 只有 PenNib 不对（第 2 节） |
| `ShouldPlay` 的打出方式 | 原版 8 个覆写、`AutoPlayType` 的全部用处（KnifeTrap、Sly 弃牌、WhisperingEarring、ImitationLearning、手动出牌） | 只有 Enthralled 看；内核 5 处自动打出调用都换成 `AutoPlayCard` |
| 变化入口 | 原版 `CardCmd.Transform*` 与 `new CardTransformation(` 的全部调用者 | 战斗内随机变化只有 EntropyPower，候选池与抽法一致（第 4 节） |
| 事件战结束 | 冒烟两处「战斗没了」的判断 | 动作途中结束的那处改了（第 5 节） |

## 10. 测试与运行记录

- 定向测试（实测）：每条的新测试修复前失败、修复后通过（见各节）。
- `cargo test --release -j 3 -p sts2-kernel -p sts2-content -p sts2-ffi --no-fail-fast`（批次 C 之后，实测）：28 个测试目标、275 通过、0 失败；批次 C 没有引起任何现有测试变化。
- 宿主运行：`tools/laplace-host-spike/run.sh r8-<角色>-<种子> --smoke --characters X --seeds 1 --seed-start N --ascension 10 --sts2 $PWD/target/release/sts2 --repo $PWD --out $PWD/target/laplace-smoke-r8`，6 局（IRONCLAD-04、DEFECT-07、REGENT-06、REGENT-07、IRONCLAD-09、NECROBINDER-10），运行前 `pgrep -x "Slay the Spire 2"` 无游戏进程，每次运行后存档 / mods / 模组用户目录比对无差异。用的二进制是批次 A 之前（甲 1~5 修完）构建的。批次 C 提交后用最终二进制又把 `SMOKE-REGENT-06`、`SMOKE-DEFECT-07` 各跑一次（`target/laplace-smoke-r8-final/`）：两局 0 场对不上，结局、层数、战斗数与上一遍相同；比对同样无差异。
- 没跑：全量对拍、三份语料全量求解、全量路线回放、整批 60 局冒烟（按分工由协调者统一回归）。批次 A / B / C 没有对应的冒烟局，只有单元测试。

## 11. 统一回归时建议重点看

1. **批次 C**：致死那一下的连带效果现在照常执行。涉及 LizardTail / FairyInABottle 的场次、带 RedSkull 的场次、敌方 `AfterDamageGiven` 施加能力的场次，求解结果与真游戏对拍都可能变。
2. **PenNib 取模**改变了搜索去重：持有 PenNib 的根求解路线会变（`SMOKE-DEFECT-07` 实测从第 16 场起都不同）。
3. **Enthralled**：手里有 Enthralled 时的自动打出（Bombardment、Mayhem、Havoc 类、Sly 弃牌、WhisperingEarring）现在会打出。
4. 冒烟比较口径：`deck` 不再并入还回的牌，新增 `thiefReturnedCards`；`goneBeforeStep` 改名 `goneDuringStep`。
