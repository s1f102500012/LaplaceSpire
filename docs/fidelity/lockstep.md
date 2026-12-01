# Rust 内核 vs 真游戏锁步对拍：第一批结果（2026-11-30）

对拍器见 `tools/lockstep-host/`（用法在它的 README 里）。环境：游戏 v0.114.0、dotnet 9.0.109、上游 CombatSolver b3398d8e，`sts2` 为本仓库的 release 构建。
本文的数字都是实测。读码得出的判断标「读码」；只是推断、没有验证的标「推断」。

## 结论

- 走到了 M4。各阶段都有实测产出。
- 20 场（种子 4026）：共 480 步。460 步比较了状态，20 步只比结局（战斗在这一步结束），跳过 0 步。有差异的步共 110 步，其中 47 步只有「出牌序号口径」一类差异，见下文 A 类。
- 50 场（种子 4026）：共 1085 步。1035 步比较了状态，50 步只比结局，跳过 0 步，有差异的步 265 步。
- 结局全部一致：70 个只比结局的步里，Rust 都给出了 `CombatEnded`，胜负与真游戏相同；没有出现「真游戏还在打、Rust 已结束」的情况。
- 抓取器在离线宿主里 0 失败，Rust 导入 0 失败，20 场和 50 场都是这样。
- 确认了一个 Rust 内核错误：Vambrace 读空牌柄。已追加到 `docs/known-issues.md`。其余差异的归类见下表。

## 各阶段数字

| 阶段 | 命令要点 | 结果 |
|---|---|---|
| M0 接线 | `--upstream-fuzz --fights 1` | 1 场 30 步，`diff_buckets=0 crash_buckets=0`，与上游宿主一致。存档、mods、CombatSolver/Sentry 三组快照都没有差异 |
| M1 抓取+导入 | `--mode capture --fights 5`，以及 `--fights 20` | 5 场：122 步，抓取 122/122 成功，导入 122/122 成功。20 场：480 步，抓取 480/480，导入 480/480 |
| M1 往返 | 同上；每步用 `actions=[]` 走一遍导入→导出，再与 S_k 比较（规范化后） | 往返差异只有三类：<br>• `characterId` 和 `player.effectiveMaxEnergy`：每步都有，已列入忽略名单。<br>• 空牌柄被导出成 0：20 场里有 34 步，已在规范化中处理。<br>• 牌关键词顺序：已在规范化中处理。 |
| M2 小规模对拍 | `--fights 5` | 修正后 122 步：117 步比较了状态，5 步只比结局，跳过 0 步，22 步有差异。<br>首轮跳过的 12 步都是自用药水「requires a player target」，补上玩家柄后不再跳过 |
| M3 20 场 | `--fights 20 --seed 4026` | 见「结论」。选牌步 54 步全部参与了比较，其中 53 步把 HotKernel 的选牌映射成了 Rust 的 `choices` |
| M3 50 场 | `--fights 50 --seed 4026` | 见「结论」。选牌步 64 步全部参与了比较，映射成功 62 步。另有 2 步 Rust 没有弹出选牌，照常比较。补自用药水目标 109 次 |
| M4 语料 | `--export-roots`，然后 `sts2 bench target/lockstep/roots --nodes 2000` | 50 个根全部能读、能解：胜 40、负 10、错误 0，节点合计 85754，耗时 1.9 s |

运行时间：20 场约 27–72 s，50 场约 80 s。耗时主要花在子进程上：50 场共调用 2292 次，合计 65 s。

## 宿主元数据与 act_index/map_*（实测）

- 用 50 个根状态各做一步 `EndTurn`，一次并入 `CaptureHostMetadata`，一次不并入，再比较两次的结果。50/50 的结果都不一样：
  - `totalFloor` 50 个根全变成 0；`characterId` 36 个、`ascension` 26 个、`gameMode` 18 个、`runModelIds` 18 个、`dominionId` 15 个被置空或变成默认值。
  - **11/50 个根在推进一步后，玩家生命值不同**，`damageHistory` 也随之不同，原因是进阶等级等没传进去。
  - 这证实了上一位同事的推断：不并入元数据，这些字段就会被静默置空，而且会改变战斗结果。对拍器已照 `host_wire.rs` 1580-1599 行把元数据并进 state，并过滤掉 `MULTIPLAYER_SCALING`。
- `act_index/map_col/map_row`：`LiveStateJson` 里没有这三个字段，从 `step` 入口传不进去，导入后为 0。实测的场景里，`actIndex` 取 0/1/2，`mapCol` 取 0 或 3，都不为 0。直接后果见下文 D 类（读码确认）：新生成怪物的 RNG 种子是 `run 种子 + map_col + map_row + act_index + combat_id`（`sts2-kernel/src/commands/creature.rs` 644-648 行）。这记为已知限制，没有绕过。

## 抓取器在离线环境里的表现（实测）

- 抓取器此前只在游戏主线程里调用过。这次在离线宿主的步边界上调用，20 场 940 次、50 场 2120 次，全部成功，没有任何异常，不需要绕行。
- `BattleDamageSnapshot` 传的是全零：它只影响返回值里的 `PriorBattleHpLost`，不进入 state。
- 没有调用准入检查 `AssessHostEligibility`。

## 规范化（`sts2 diff-state --canonical`，实现在 `sts2-cli/src/canonical.rs`）

抓取器每次抓取，柄号都从 1 重新编起；Rust 推进后沿用推进前的编号，新牌接着往后编。规范化就是把「纯编号」去掉，换成按内容和位置的引用。

| 字段 | 性质 | 规范化做法 |
|---|---|---|
| `cards[].handle`、`creatures[].handle` | 纯编号 | 删除 |
| 顶层 `cards` 数组 | 按柄号排列 | 删除。牌的内容放进 `player.hand/draw/discard/exhaust/play/deck`（按原牌堆顺序）；不在任何牌堆里的牌放进 `offPileCards`，按内容排序 |
| `player.{hand,draw,discard,exhaust,play,deck}Handles` | 柄号引用 | 换成同名去掉 `Handles` 的数组，元素是牌的完整内容 |
| `cards[].deckCardHandle`、`cloneOfHandle` | 柄号引用 | 换成引用串 `<牌堆>[<位置>]:<cardId>+<升级>`，牌堆外的牌写作 `off:<cardId>+<升级>` |
| `creatures` 数组 | 顺序是抓取器的注册顺序 | 换成对象：玩家的键为 `player`，其余为 `c<combatId>`。`combatId` 是游戏的真实状态，保留并参与比较 |
| `allyHandles` `enemyHandles` `escapedHandles` `removedHandles` `spawnedEnemyHandles` `petHandles` | 生物柄引用 | 换成 `player` 或 `c<combatId>:<monsterId>`。`removedHandles` 是集合（Rust 只做 contains/push），排序后比较 |
| `powers[].applierCreatureHandle`、`damageHistory[]` 的三个生物柄 | 生物柄引用 | 同上 |
| `damageHistory[].cardSourceHandle` | 牌柄引用 | 换成牌引用串 |
| `privateFields`/`setupFields` 里 kind 为 `CardHandle` `CreatureHandle` `CardHandleArray` `CreatureHandleArray` `CardIntMap` `CreatureDecimalMap` `CardPairArray` 的值 | 柄号引用 | 换成引用串；两种 Map 按引用串排序 |
| 牌的 `localKeywords` `keywordsAddedFromOutside` `keywordsRemovedFromOutside` | 集合 | 排序。抓取器按游戏内部顺序列出，Rust 按位标志的顺序导出，M1 往返实测顺序不同 |
| 私有字段中取默认值的项（0、false、null、空串、空数组/Map，以及空的 CardHandle/CreatureHandle） | 缺失与默认等价 | 删除。读码：Rust 读取时都显式给默认值，例如 `get_bool_field(.., "SmoggyPower._skillCardPlayStartedThisTurn", false)`；空柄在导入时 `unwrap_or(0)` 变成 0，M1 往返实测 34 步有这种情况 |
| 已死亡且已脱离的生物的 `monster` | 只有一边有 | 删除。抓取器在 MoveStateMachine 清空后不导出它（`InCombatLiveStateCapturer.cs` 593 行），Rust 仍保留 |
| `nextCreatureId`、`combatId` 及其余字段 | 游戏状态 | 不动 |

解析不到的柄写作 `?card#<柄>` / `?creature#<柄>`，照常参与比较，不会被静默吞掉。

单元测试有 8 条，见 `canonical.rs` 的 `tests` 模块：重编号后相等、各种引用都能解析、真实内容差异保留、牌堆顺序差异与悬空引用可见、关键词集合、默认值私有字段、移除集合与死亡怪物、牌堆外的牌排序。

## 忽略名单（`tools/lockstep-host/ignore.txt`）

| 模式 | 理由 | 20 场忽略处数 | 50 场忽略处数 |
|---|---|---|---|
| `characterId` | 写法不同：Rust 导出 `IRONCLAD`，抓取器写 `CHARACTER.IRONCLAD`。M1 往返每步都出现；而且这是对拍器并进去的元数据，不是战斗状态 | 460 | 1035 |
| `player.effectiveMaxEnergy` | 只有 `sts2 step` 的导出带这个字段（`sts2-ffi/src/lib.rs` 在导出后另算），抓取器没有对应字段 | 460 | 1035 |
| `offPileCards` | 牌堆外的牌只作为引用目标存在。Rust 导出时过滤掉了 `removed_from_state` 的牌，抓取器则把被引用的牌都列出来。引用处仍按引用串参与比较 | 99 | 201 |
| 合计 | | 1019 | 2271 |

## 差异分类（20 场；50 场的类分布相同，数量约为 2.4 倍）

「步数」= 出现过这一类的步数，「仅此」= 差异只有这一类的步数。

| 类 | 主要路径 | 步数（仅此） | 50 场步数 | 归因 | 依据 |
|---|---|---|---|---|---|
| A 出牌序号口径 | `semanticHistory.cardBlockGains[*].playOrdinal`、`player.counters.first{Wah,Cho,Ki}PlayOrdinalThisTurn` | 51（47） | 129 + 18 | 比较口径：抓取器与 Rust 的编号方式不同 | 读码：抓取器按整场战斗从 1 计数（`InCombatLiveStateCapturer.cs` 675-691、760-766 行）；Rust 按本回合计数，`card_plays_started_this_turn + 1`（`sts2-kernel/src/engine.rs` 1129 行）。读取方会拿它和 `cp.play_ordinal` 作相等比较（`sts2-content/src/powers/batch_n_z.rs` 5830、6857、6907 行），所以同一回合中途导入后，Cho/Wah 相关能力和 UnmovablePower 可能判错（推断，没有构造复现） |
| B 伤害记录 | `damageHistory[*].*` | 17（11） | 50 | Rust 内核：记录顺序与原版不同 | 实测（Necrobinder 对 Sewer Clam）：怪物攻击同时打到玩家和 Osty 时，两边记录的条目内容相同、顺序相反；另有一条自伤记录，原版 `dealer=player`，Rust 为空。根因代码没有定位。非 Osty 的场次（Fool、Regent 等）也出现了这一类，没有逐个核对 |
| C 费用表示 | `temporaryCostOverride*`、`localEnergyModifiers` | 22（18） | 43 | 主要是比较口径（推断）；少数是真差异，没有核实 | 读码：抓取器把 `temporaryCostOverride*` 恒写为 null（`InCombatLiveStateCapturer.cs` 551-553 行），原版只用 local modifiers 表达费用，Rust 另外维护一份覆盖值。另外几种情况：`FreeThisCombat` 对 `SetThisCombat`（实测）、两条 `AddUntilPlayed` 被合成一条 -2（实测）、Enlightenment 之后 Patter 少一条 modifier（实测）。实际费用是否一致，没有核实 |
| D 新生成怪物 RNG | `creatures.*.monster.rng.s0..s3` | 6（4） | 15 | 已知限制：act_index/map_* 进不了 step | 实测：Pull Aggro 召唤出的 Osty，在 Rust 里的 RNG 与 Terror Eel 的 RNG 完全相同。Eel 的种子 = run 种子 + act 1 + combat_id 1，Osty 在 Rust 的种子 = run 种子 + 0 + combat_id 2，两者正好相等。读码见 `creature.rs` 644-648 行 |
| E floorAddedToDeck | `player.{hand,discard}[*].floorAddedToDeck` | 11（7） | 21 | Rust 内核：克隆或生成的牌不带这个值；对 Rust 的战斗无影响（读码） | 实测：Anger 复制出的牌、Music Box 复制出的牌、塔罗牌等，原版为 1，Rust 为 null。Rust 里没有任何读取方；原版是否有读取方没有查 |
| F 外加关键词 | `player.hand[*].keywordsAddedFromOutside` | 3（0） | 14 | 表示差异，大概率无影响 | 实测：Music Box 复制出的牌，两边的 `localKeywords` 都带 Ethereal；原版另外在 `keywordsAddedFromOutside` 里也记了一次，Rust 没记 |
| G arrows | `player.arrows` | 4（4） | 4 | 未归因 | 实测：Ironclad 结束回合、Defect 打出 Reboot 之后，原版多出一个 `Retrieved` 箭位，Rust 没有。原因没有查 |
| H 虱子 `_curled` | `LouseProgenitor._curled` | 4（2） | 4 | 表示差异，对战斗无影响（读码） | 原版的 `Curled` 只控制动画和音效；Rust 把它写在 privateFields，抓取器则放在 setupFields |
| I 充能球原始值 | `player.orbs[*].rawEvokeValue/rawPassiveValue` | 2（2） | 4 | 表示差异（读码，只看了 Dark） | Rust 里 None 表示用基础值（`orbs_enchantments_afflictions.rs` 132 行，Dark 为 6）；实测原版此时就是 6。Glass 球没有核对 |
| J Vambrace | `player.block`、`Vambrace.*` | 1（0） | 1 | **Rust 内核错误（已确认）** | 见 `docs/known-issues.md`：空牌柄导入成 0，`relics/batch_n_z.rs` 的 `get_card_handle` 没有 `> 0` 守卫，第一次用牌获得格挡时没有翻倍（实测 4 对 8） |
| K 克隆方向 | `cloneOfHandle`/`deckCardHandle` | 1（0） | 1 | Rust 内核：打出 Hologram 后，哪一张是原件、哪一张是克隆，两边相反（实测）。影响没有评估 | |
| L 悬空引用 | `DampenPower._downgraded`、`damageHistory.cardSourceHandle` | 1（1） | 6 | 比较口径 | Rust 不导出已移除的牌，引用解析成 `?card#柄`，而原版那边是 `off:…` |
| 其他（只在 50 场里） | Compact 之后手牌顺序、`AutomationPower._cardsLeft`、`CeremonialBeast._isInSecondPhase` 等两项、`ArtOfWar`、`PenNib` | — | 各 1–4 | 各不相同 | `PenNib._attacksPlayed`：原版存的是模 10 的值，Rust 存 10 但判断时用 `% 10`，等价（读码）。`ArtOfWar`：原版在 AfterEnergyReset 里读完就清零，Rust 不清零，只在同一处读取，等价（读码）。CeremonialBeast 的两个字段抓取器根本没有导出，导入后 Rust 会读到默认值（推断有风险，没有核实原版对应的状态）。Compact 之后手牌顺序不同、Automation 计数缺失：未归因 |

20 场里去掉只含 A 类的步，有真实差异或未归因差异的步共 63 步；50 场约为 141 步（由当时的输出相减得到，没有精确复核）。

## 已知限制

- `act_index/map_*` 进不了 step，D 类是它的直接后果。其他依赖幕数或地图坐标的效果同样不可比。
- 只覆盖上游模糊测试生成的场景，动作只取 HotKernel 选得出来的那些。
- 结局步只比较胜负，不抓结束后的状态。
- `offPileCards` 整体被忽略。牌堆外的牌如果内容不同，只能通过引用处发现。

## 没做成或要注意的事

- **存档目录快照出现过一次差异，原因不在本对拍器，但规则要求停下，所以停了**。最后一次复跑 20 场时（15:17:36–15:18:08），存档快照显示三个文件有变化：`HextechRunes/rune_config.json`、`combat_solver_settings.json`，以及新建的 `logs/CombatSolver/761-…/process.jsonl`。只读核查的结果：
  - 同一时刻 15:17:59，另一个会话启动了真游戏本体：PID 761，`Slay the Spire 2 --headless --quit-after 1500`，由 `$HOME/sts2-mods/tools/verify_headless_load.sh HextechRunes` 拉起。
  - 新建的日志目录名就叫 `761-…`，与这个 PID 对应；文件的 mtime 是 15:18:02。
  - 本对拍器不加载 HextechRunes。
  
  因此判断这三处变化来自那次游戏启动（推断，证据是 PID 和时间）。按规则停下后，计划中的 50 场复跑没有执行。50 场的数字来自 15:11 那一次运行，那次运行前后快照没有差异。
- 那次 50 场运行的产物目录，在复跑前被我删掉了（误操作）。50 场的数字和类别来自当时的终端输出。20 场的完整产物都在 `target/lockstep/m3-20/`（含复现包）。
- B 类只核对了 Osty 的样本；C、G 两类没有深挖。
