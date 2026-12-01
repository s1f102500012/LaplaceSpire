# 求解器对比里 Rust 未被采纳的场：定位、真游戏裁决与偷窃遭遇（2026-12-01）

分支 `fix/versus-rejects`（起点主线 `3d88f34`）。起因：`--versus` 随机 150 场（种子 9101–9103，每种子 50 场，30 秒档，并行度 4）里 Rust 有 7 场没有被采纳的结果；之后上游固定评测根两批（19 + 120 场，见第 1 节）又出现 7 场同类拒绝，一并处理。

结论先行：

| 分组 | 场 | 第一处分歧 | 真游戏 | 谁错 | 处理 |
|---|---|---|---|---|---|
| A 击杀后的收尾 | `s9101` 第 4 场 `sweep_004_necrobinder_blitz_slithering_strangler_normal` | 最后一步 `BASH+1` 击杀：Rust 手牌 5，HotKernel 4 | 手牌 4（RightHandHand 留在弃牌堆），`BASH+1` 留在打出区 | **Rust** | 修（83e17e3），重跑已采纳 |
| B 击杀后的星 / 能量 | `s9102` 第 5 场 `sweep_005_fool_dread_soul_nexus_elite`、`BIG-REGENT-ELITE-01` | 最后一步 `KNOCKOUT_BLOW` 击杀：星 Rust 0 / 1，HotKernel 5 / 6 | 星 0 / 1；能量 0（Rust 1）；`KNOCKOUT_BLOW` 留在打出区（Rust 进了弃牌堆） | 星：**HotKernel**；能量、打出区：**Rust** | Rust 两处修（83e17e3）；HotKernel 记录，仍被拒 |
| C 击杀后的抽牌 / 能量 | `BIG-REGENT-ELITE-00`（蜈蚣精英） | 最后一步 `GOLD_AXE` 击杀：手牌 Rust 2，HotKernel 3 | 手牌 2、能量 0（Rust 1）、`GOLD_AXE` 留在打出区 | 手牌：**HotKernel**；能量、打出区：**Rust** | 同上 |
| D 蜈蚣三段同时死 | `dev-03-regent-elite`、`BIG-IRONCLAD-ELITE-07`、`BIG-REGENT-ELITE-09`、`BIG-NECROBINDER-ELITE-08` | 一次多段 / 群体伤害打死全部段：Rust 判全灭、战斗结束；HotKernel 只算 1 个死、不结束 | 战斗结束（胜利），终局与 Rust 自称一致 | **HotKernel** | 记录；另 2 场被采纳的蜈蚣胜局放回真游戏也成立 |
| E 自动打出的目标 | `BIG-SILENT-BOSS-07`（亲族首领） | 第 12 步 `KNIFE_TRAP`：Rust 让目标死后剩下的小刀改打另一个敌人 | 剩下的小刀仍打死掉的目标，另一个敌人不掉血；照 Rust 路线走到底真游戏**战败**（Rust 自称胜 57） | **Rust**（虚报胜利） | 修（8d38239），重跑已采纳，新路线真游戏胜 50 = 自称 |
| F 偷窃遭遇 | 5 场 `no_request` | 上游准入规则把偷窃遭遇一律交给 C# | — | — | `--force-theft` 开关；14 场对比两边胜负 / 掉血 / 用药一致或 Rust 更好，5 + 1 条路线真游戏走通 |

## 1. 工具改动

- `--versus --specs LIST`（1e0227f）：按上游 `--bench-corpora`（`QualityBenchRunner.RunSingleFight`）的建局方式，在「生成场景规格」文件上取第一个玩家回合为根，其余流程不变。协调者要的两批（上游 19 个固定根、照 `GA-SILENT-BOSS-00-spec.json` 生成的 120 个规格）结果在 `target/lockstep/corpora-versus/{fixed,big}/`，汇总由协调者做。每场记 `fixedBudget` / `budgetOverrideMs`，139 场全是 `false` / 空，确认建局没有打开固定预算。原定先用 3 个规格试跑估时，因为固定根那批里两个同格式的 `GA-*-spec` 每场约 5 秒，跳过了试跑直接跑，120 场实际用时 358 秒。
- `--versus --force-theft`：见第 4 节。
- `--replay-scenario-routes`（新文件 `ScenarioRouteReplay.cs`，`LockstepProgram.cs` 加入口）：与 `--replay-routes` 相同的逐步比较与结局口径，真游戏一侧改为重建 `--versus` 的随机场景（种子 + 场号）或规格场景，另在 `Hook.AfterCombatEnd` 入口记真游戏的手牌、各牌堆张数、打出区、星、能量、金币（`livePilesAtEnd`），用来裁决终局牌堆 / 星 / 能量。单条路线的流程是 `RouteReplay.cs` `ReplayOne` 的副本，只换了开局一段（`RouteReplay.cs` 正由 `kernel/terminal-summary` 分支修改，这里没动它；合并后可以把开局抽成参数、删掉副本）。路线文件由 `tools/lockstep-host/scenario_routes.py build` 从 `--versus` 的 `requests/`、`rustroute/` 生成（`sts2 teacher-convert` 把宿主轨迹解析成 PlannedAction）。
- 规格建局函数抽成 `VersusRunner.StartSpecCombat`，两处共用。

## 2. 回放分歧（甲）

定位方法：`rustroute/<配置>/<场>.json` 里有 HotKernel 逐步摘要；同一条轨迹用 `sts2 teacher-convert <请求> <rustroute>` 在 Rust 上逐步回放得到同形摘要，逐步比较找第一处不同；再用 `--replay-scenario-routes` 把同一条路线放回真游戏，看逐步比较与 `livePilesAtEnd`。

### 2.1 原版在「击杀最后一个敌人」之后做什么

读码（`.local/decompiled/`，只读）：

- `CardModel.OnPlayWrapper`：`OnPlay` 之后照常调 `Hook.AfterCardPlayed`（条件只是 `IsInProgress`，正在结束时仍为真；它用 `combatState.IterateHookListeners()`，**不经过** `IterateCombatHookListeners` 的 `ShouldSkipCombatEffect` 门控），之后把打出的牌送回结算牌堆，用的是 `CardPileCmd.Add`。
- `CardPileCmd.Add`：目标是战斗牌堆且 `CombatManager.IsEnding`（战斗进行中、主要敌人全死、没有阻止结束的能力）时，一律不移动，返回失败。所以击杀最后一个敌人的那张牌**留在打出区**；监听者里想把牌移进手牌的（RightHandHand）也失败。
- `PlayerCmd.GainEnergy`：`IsEnding` 时不加；`PlayerCmd.GainStars`：`ShouldSkipCombatEffect` 时不加。
- 战斗真正结束（`EndCombatInternal` → `Hook.AfterCombatEnd`）在整个动作结束之后，宿主在 `Hook.AfterCombatEnd` 入口抓的牌堆就是动作结束时的牌堆。

### 2.2 分组 A：`s9101` 第 4 场（Rust 错）

- 第一处分歧：第 15 步（最后一步）`BASH+1` 打死最后一个敌人。前 15 步 Rust 与 HotKernel 逐步一致。Rust 手牌多一张 `RIGHT_HAND_HAND`（弃牌堆里那张被 AfterCardPlayedLate 拉回手）；Rust 的 `BASH+1` 进了弃牌堆，两项一进一出，弃牌堆张数恰好相同。
- 真游戏（`--replay-scenario-routes`，同种子同场号重建，开局根与 Rust 求解用的根逐字段比较只有 `runModelIds` 一类不分层差异）：16 步逐步比较 0 处实质差异，终局 `livePilesAtEnd`：手牌 `STRIKE_NECROBINDER ×2, RIGHT_HAND_HAND, SEEKING_EDGE`（4 张），弃牌堆 13，打出区 `BASH+1`。HotKernel 对，Rust 错。
- Rust 原因：`sts2-content/src/cards/necrobinder.rs` RightHandHand 用 `card_pile::add_sync`（不查正在结束）；`sts2-kernel/src/engine.rs` `conclude_card_play` 把打出的牌送回结算牌堆也用 `add_sync`。
- 修复（83e17e3）：RightHandHand 改用 `card_pile::add_and_notify`（查正在结束、移动成功时触发换牌堆钩子，与 `CardPileCmd.Add` 同义）；`conclude_card_play` 的一般结算牌堆分支在 `is_ending_checked` 为真时不移动。测试 `cards_regent_necro::killing_blow_leaves_card_in_play_and_right_hand_hand_in_discard`（修复前失败于 RightHandHand 断言）。`cards_defect::adaptive_strike_records_generation_when_combat_is_ending` 原来断言击杀的牌进弃牌堆，按真游戏改为留在打出区。
- 重跑（`--only-fight 4`）：Rust 被采纳，胜 90，与 C# 相同。

### 2.3 分组 B / C：星、能量、抽牌（两边各错一部分）

- `s9102` 第 5 场：第 30 步（最后一步）`KNOCKOUT_BLOW` 击杀。HotKernel 星 5、弃牌堆 11、能量 1；Rust 星 0、弃牌堆 12、能量 1。真游戏：星 0、弃牌堆 11（`KNOCKOUT_BLOW` 在打出区）、**能量 0**。
  - 星：Rust 对。HotKernel `HotRegentNecro.cs` 513–528 行在击杀后直接调 `HotCombatEngine.GainStars`，而 `HotCombatEngine.Damage.cs` 1327–1343 行的 `GainStars` 不查正在结束（原版 `PlayerCmd.GainStars` 查 `ShouldSkipCombatEffect`）。
  - 能量：两边都错。能量来自遗物 GremlinHorn（敌人死亡时 +1 能量、抽 1）。原版走 `PlayerCmd.GainEnergy`，正在结束时不加。Rust `sts2-content/src/relics/batch_a_m.rs` 用私有的 `gain_energy_direct` 直接加（也绕过能量增益修正）；HotKernel `HotRelics.cs` 1879–1881 行调 `HotCombatEngine.GainEnergy`（`HotCombatEngine.Damage.cs` 1311–1318 行，同样不查）。
  - 打出区：Rust 错（同 2.2）。
- `BIG-REGENT-ELITE-01`（BYRDONIS_ELITE）与 `s9102` 第 5 场同因（星 1 / 6，真游戏 1）。
- `BIG-REGENT-ELITE-00`（蜈蚣精英，带 GremlinHorn）：最后一步 `GOLD_AXE` 击杀；HotKernel 手牌多一张 `SHINING_STRIKE`（GremlinHorn 的抽 1，`HotRelics.cs` 1880 行 `DrawCards` 不查正在结束），Rust 不抽。真游戏手牌 2、能量 0：手牌 Rust 对、能量 Rust 错（GremlinHorn）。
- Rust 修复（83e17e3）：GremlinHorn 改用 `gold::gain_energy`（查正在结束、过能量增益修正），删掉 `gain_energy_direct`（只有这一处用）。测试 `relics_a_m::gremlin_horn_no_energy_when_last_enemy_dies`（修复前能量 3、应为 2）。
- 修复后重跑：三场仍被拒，拒绝原因变成 HotKernel 一侧的错（`s9102` 第 5 场 `Energy mismatch: Rust=0, HotKernel=1`、`BIG-REGENT-ELITE-00` 同、`BIG-REGENT-ELITE-01` `Stars mismatch: Rust=1, HotKernel=6`）。修复前的路线放回真游戏都完整走通，终局胜负、生命、最大生命、用药、金币与 Rust 自称一致（这几项本来就不受这些分歧影响）。

### 2.4 分组 D：蜈蚣三段同时死（HotKernel 错）

- 第一处分歧都在一次多段或群体伤害打死全部段的那一步（`dev-03-regent-elite` 第 21 步 `SEVEN_STARS`，`BIG-IRONCLAD-ELITE-07` 第 7 步 `HOWL_FROM_BEYOND`）：Rust 判三段全死、战斗胜利；HotKernel 只记 1 段死亡、战斗不结束（`BIG-IRONCLAD-ELITE-07` HotKernel 还多抽了一张 `FIGHT_ME`）。
- 真游戏：两场都在这一步战斗结束、胜利，逐步比较 0 处实质差异，终局与 Rust 自称一致（胜 75/75、胜 77/80）。原版 `ReattachPower` 没有 `ShouldStopCombatFromEnding`；三段都死时战斗按主要敌人全灭结束。
- HotKernel 错。位置是推断（没有在 HotKernel 里单步调试）：段死亡时由 `HotMonsters.cs` 4255–4269 行 `HasPendingDeathContinuationPower` 用 `AreAllOtherReattachSegmentsDead`（3794–3811 行）逐段判断「会不会重连」，同一动作里先死的段当时看到别的段还活着，被记为待重连，后面的段死后没有再回头改判。
- 协调者担心的「Rust 把会重连的段算成击杀、虚报胜利」不成立：另挑两场**被采纳**的蜈蚣胜局 `BIG-NECROBINDER-ELITE-05`（胜 25/66，用药 1）与 `BIG-SILENT-ELITE-03`（胜 23/70，用药 1）放回真游戏，分别 16、63 步逐步比较 0 处实质差异，终局与自称一致。
- 其余两场（`BIG-REGENT-ELITE-09`、`BIG-NECROBINDER-ELITE-08`）修复后重跑，拒绝原因不变（同一类 `killed enemy count mismatch`），按同组定性，没有逐场放回真游戏。

### 2.5 分组 E：KnifeTrap 的目标（Rust 错，虚报胜利）

- 第一处分歧：第 12 步 `KNIFE_TRAP`（目标：22 血的亲族随从，消耗堆里 7 把小刀）。Rust：目标被打死后，剩下的小刀用 `CombatTargets` 随机改打另一个随从（47 → 35，随机数计数 +3）。真游戏：剩下的小刀仍以死掉的目标打出、不造成伤害，另一个随从 47 不变，`CombatTargets` 不动。之后 32 步有实质差异，照 Rust 路线走到第 43 步真游戏**战败**，Rust 自称胜 57。
- 原版 `CardCmd.AutoPlay`：`AnyEnemy` / `AnyAlly` 只在传入目标为空时随机选，非空就照用，不查死活。
- Rust 原因：`sts2-kernel/src/commands/autoplay.rs` `play_cards_core` 在固定目标不在活着的候选里时随机重抽。
- 修复（8d38239）：`AnyEnemy` / `AnyAlly` 有固定目标就照用（`AnyPlayer` 分支没改）。现有调用里只有 KnifeTrap 与一个已经自己随机选好目标的路径传固定目标，行为与原版对齐。测试 `cards_silent::knife_trap_keeps_dead_target_for_remaining_shivs`（修复前另一个敌人 84、应为 88）。
- 重跑：Rust 被采纳（胜 50，C# 胜 63）；新路线放回真游戏，50 步走通、0 处实质差异，胜 50/70 与自称一致。

## 3. 甲的结论：工具链里这类拒绝怎么看

- 这 9 场拒绝里，HotKernel 自己有 4 类错（蜈蚣同时死、击杀后加星、击杀后加能量、击杀后抽牌）；Rust 有 3 类错（击杀后的牌堆移动、GremlinHorn 能量、KnifeTrap 目标），前两类只影响终局记账字段，第三类改变胜负。
- 今后整局系统把路线放回**真游戏**回放、不经过 HotKernel：上面所有「HotKernel 错」的场，Rust 路线在真游戏里都完整走通、终局与 Rust 自称一致（第 2.3、2.4 节）。HotKernel 的 `replay_state_divergence` 只能当提示，不能当判决；但它也确实抓到了一个真的 Rust 错（KnifeTrap），所以「被拒就放回真游戏查一遍」比「被拒就忽略」稳妥。

## 4. 偷窃遭遇（乙）

### 4.1 开关

`--versus --force-theft`（`VersusRunner.BuildTheftRequest`）：上游 `InCombatRustKernelEligibility.AssessSearchPolicy` 对任何非空 TheftPolicy 判不支持，`InCombatRustKernelPolicyMapper.TryBuildPolicy` 因而返回空（`no_request` 的直接原因是这一条，`theft_encounter_unsupported` 那条在离线宿主里本来就没调）。开关打开时用去掉 TheftPolicy 的策略快照调同一个 `TryBuildPolicy`，再把结果的 `theftPolicy` 改回 `PreserveResources`、`potionPolicy` 按 `TryBuildPolicy` 自己的规则改成 `Smart`；其余字段只依赖 TheftPolicy 以外的输入，与上游构造的相同。求解与裁判照旧（Materializer 用带 TheftPolicy 的真实策略回放）。上游文件没改。

### 4.2 原版规则摘要（读码）

- **偷金币**：GremlinMerc 的三个招式各调一次 `ThieveryPower.Steal`：失去 `min(层数, 当前金币)`，累计到能力的 `Gold` 变量（`GoldLossType.Stolen`）。
- **偷牌**：ThievingHopper 的 `THIEVERY_MOVE` 从牌组里随机拿牌移出战斗，记在 `SwipePower.StolenCard`；它带 `EscapeArtistPower`，几回合后 `ESCAPE_MOVE` 逃跑。
- **打死后的归还**：SwipePower 的 `BeforeDeath` 把牌加回牌组并给一个特殊卡牌奖励；GremlinMerc 死时 `SurprisePower.AfterDeath` 生成 FatGremlin（带 `HeistPower`，层数 = 被偷的金币）和 SneakyGremlin，且 `ShouldStopCombatFromEnding`；FatGremlin 死时 `HeistPower.BeforeDeath` 往战后奖励里加一份「追回的金币」。金币不在战斗中退还，是战后奖励。
- **逃跑**：逃走的小偷带走偷的东西（牌 / 金币不归还）。
- **`PreserveResources` 下搜索想保住的**：Rust 搜索里 `outstanding_stolen` > 0 或会丢金币的局面在剪枝与终局估值里按损失处理（`sts2-search/src/eval.rs`、`pruning.rs`），即优先在逃跑前打死小偷；药水策略强制 `Smart`。
- Rust 规则侧：ThieveryPower / SwipePower / SurprisePower / EscapeArtistPower 都有实现；HeistPower 臂是空的（战后金币奖励属于记账，`kernel/terminal-summary` 分支在加，这里按约定不动）。

### 4.3 规则层对拍（`--lockstep`，12 场）

种子 9101–9110 的第 30 场（`synergy_escape_theft_gremlin_hopper_030`，都是 THIEVING_HOPPER_WEAK）与种子 9103 的第 14、15 场（GREMLIN_MERC_NORMAL、THIEVING_HOPPER_WEAK），逐步锚定：**12 场 205 步（含终局 12 步）0 处差异**，终局都是胜利。覆盖统计：11 场出现了 SwipePower（偷牌发生），GremlinMerc 那场出现 SurprisePower → FatGremlin / SneakyGremlin。没覆盖到：小偷真正逃跑、FatGremlin 带着金币逃跑、ThieveryPower 实际偷到金币（9103 第 14 场是 blitz 场，第 1 回合就打死了 GremlinMerc）。

### 4.4 求解层对比（`--versus --force-theft`，30 秒档，并行度 4，14 场）

| 场 | 遭遇 | 角色 | C# 胜/终局生命/用药/回合 | Rust 胜/终局生命/用药/回合 | Rust 状态 | 未追回的偷窃 |
|---|---|---|---|---|---|---|
| 9101 #30 | THIEVING_HOPPER_WEAK | 静默猎手 | 胜/95/0/2 | 胜/95/0/2 | 采纳 | 0 |
| 9102 #30 | 同上 | 静默猎手 | 胜/87/0/4 | 胜/87/0/4 | 采纳 | 0 |
| 9103 #30 | 同上 | 静默猎手 | 胜/95/0/6 | 胜/95/0/6 | 采纳 | 0 |
| 9104–9110 #30（7 场） | 同上 | 静默猎手 | 胜/95、92、95、95、95、95、95/0 | 与 C# 逐场相同 | 采纳 | 0 |
| 9103 #14 | GREMLIN_MERC_NORMAL | 故障机器人 | 胜/90/0/2 | 胜/90/0/2 | 采纳 | 0 |
| 9103 #15 | THIEVING_HOPPER_WEAK | 储君 | 胜/98/0/2 | 胜/98/0/2 | 采纳 | 0 |
| 规格 DEFECT 05 | THIEVING_HOPPER_WEAK（第 2 幕） | 故障机器人 | 胜/47/0/6 | 胜/47/0/5 | 采纳 | 0 |
| 规格 REGENT 04 | THIEVING_HOPPER_WEAK（第 2 幕） | 储君 | 胜/42/0/6 | 胜/49/0/5 | 采纳 | 0 |

- 14 场 Rust 全部被采纳；胜负、用药 14 场相同，终局生命 13 场相同、1 场 Rust 多 7。终局金币两边都没变（开战 99，见 4.5），没有被偷走没追回的东西。
- 规格场是为了拉长战斗另写的 6 个（只带起始牌组、不加随机牌与遗物，A10），其中 4 个指定 GREMLIN_MERC_NORMAL 的建局失败（上游生成器报「没有可用的原版普通战斗遭遇」；该遭遇只在 Underdocks 的列表里），只剩 2 个小偷场可用。规格文件在 `target/lockstep/theft/specs/`（不入库）。

### 4.5 路线放回真游戏（5 场 + 1）

`9103 #14`、`9103 #15`、`9101 #30`、规格 DEFECT 05、规格 REGENT 04：5 条全部 `completed`，逐步比较 0 处实质差异，真游戏终局（胜负、生命、最大生命、用药、**金币**）与 Rust 自称、Rust 现走三方一致，金币开战 99、结束 99、战后 99。另外 2.5 节 KnifeTrap 修复后的新路线也在这一批，结论见上。

### 4.6 乙的结论

- 规则层：这批对拍没有发现 Rust 偷窃规则的错，但覆盖偏浅（偷牌发生过，逃跑和偷金币没发生过）。
- 搜索层：`PreserveResources` 下 Rust 与 C# 结局相同或更好，没有看到「放任小偷逃跑而 C# 能杀掉」的现象。这些场都是很快打完的弱遭遇，不能代表强度大、小偷有机会逃跑的局面。
- 我们自己的工具链可以把偷窃遭遇交给 Rust（`--force-theft`），前提是接受上面的覆盖限制；整局系统里建议仍以真游戏回放兜底。

## 5. 改了什么、没改什么

- 内核：`sts2-kernel/src/engine.rs`（`conclude_card_play`）、`sts2-kernel/src/commands/autoplay.rs`（固定目标）、`sts2-content/src/cards/necrobinder.rs`（RightHandHand）、`sts2-content/src/relics/batch_a_m.rs`（GremlinHorn）；测试 3 条新增、1 条按真游戏改断言。`ThieveryPower` 一带没动。
- 工具：`VersusRunner.cs`（`--specs`、`--force-theft`、`StartSpecCombat`）、新增 `ScenarioRouteReplay.cs`、`scenario_routes.py`，`LockstepProgram.cs` 加入口与帮助；`RouteReplay.cs`、`PickMapping.cs`、`LockstepTerminal.cs` 只读复用。
- 没改：上游 HotKernel 的 4 处错（记在本文与 `docs/known-issues.md`）；HeistPower 的战后金币奖励（记账，另一分支）。

## 6. 已知边界

- 只跑了点名的定向运行，没有跑全量对拍、全量求解或全量路线回放。`cargo test --release -p sts2-kernel -p sts2-content` 全部通过。
- `conclude_card_play` 的改动只覆盖一般结算牌堆分支；结算到「移出战斗」（`PileType::None`）与「消耗」的分支没改，没有核对原版这两条在正在结束时的行为。
- 同类「钩子里直接 `add_sync` 移牌、不查正在结束」的写法在内容层还有约 40 处，这次只改了 RightHandHand；其余多数不在 AfterCardPlayed 这类不受门控的钩子里，没有逐条核对。
- 蜈蚣分组里 HotKernel 的出错位置是读码推断。
- 偷窃：逃跑、偷金币、FatGremlin 带金币逃跑都没在对拍或对比里发生过。

## 7. 运行与存档比对

每次运行宿主都经 `tools/lockstep-host/run.sh`。

- 15:01:52 之前：`cv-smoke`、`cv-fixed`（19 场）、`cv-big`（120 场，14:53–14:59）、`replayA`（2 条路线，14:59）——存档、mods、CombatSolver/Sentry 三份清单都无差异。
- 15:01:52 用户启动了游戏本体（pid 805）。当时用的检查 `pgrep -x SlayTheSpire2` 匹配不到真实进程名 `Slay the Spire 2`，所以没有发现。15:06 的 `replayB`（7 条路线）报了差异：存档目录下 `combat-solver-routes/` 两个文件被删、两个新文件出现（约 41–47 KB 一个），`logs/CombatSolver/805-…/combat-….jsonl` 大小变化；CombatSolver 用户目录 `run-statistics-v1/` 与其中一个 `.run.json`（1117 → 1375 字节）。日志目录名里的 805 就是游戏进程号，这些都是游戏里的模组在写，归因于外部进程；当时没有立刻停下（还没意识到游戏在跑），分析时才发现，之后没有再运行宿主，直到游戏退出（检查改为 `pgrep -x "Slay the Spire 2" || pgrep -x SlayTheSpire2`）。
- 游戏退出后：`rerunC`（7 场）、偷窃锁步 12 次、偷窃对比 12 + 2 次（规格那次跑了两遍，第一遍建局全失败）、`rerunA` 2 次、`replayC`（6 条）——全部无差异。
