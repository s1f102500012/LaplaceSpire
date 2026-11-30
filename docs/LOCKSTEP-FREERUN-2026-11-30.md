# 锁步对拍：连走模式与 A/B/C/G 四类差异的定性（2026-11-30）

接 `docs/LOCKSTEP-2026-11-30.md`。那一轮每步都以真游戏状态为锚，Rust 状态里的偏差会在下一步被抹掉，所以「记账类差异有没有害」答不了。这一轮给对拍器加了连走模式（`--anchor turn|fight`），并补了带宿主上下文的单步入口 `sts2 step-host`。

环境与上一轮相同：游戏 v0.114.0、上游 CombatSolver b3398d8e、种子 4026、`--max-turns 30`，`sts2` 为 release 构建。
标注约定：「实测」是本轮运行的输出；「读码」是读两边源码确认的；「推断」是没有验证的判断。

## 结论

| 类 | 定性 | 一句话依据 |
|---|---|---|
| A 出牌序号 | **接口约定问题** | 抓取器按整场编号，Rust 按回合编号。两边各自对原版的「比 CardPlay 引用」都是自洽的替代（读码）。连走 70 场里记账层一直有差异，但实质层从没因此发散（实测）。回合中途从抓取状态导入时，整场序号可能撞上回合内序号，导致误触发（合成实测：ViolentChord 多打 5 点） |
| B 伤害记录 | **表示差异，另含一处 Rust 内核错** | 顺序相反：Rust 的读取方都只查存在或计数（读码），连走中从不引起实质发散（实测），已在规范化里按多重集比较。自伤牌的 dealer 为空：原版是玩家（读码），这是 Rust 错，记入 KNOWN-ISSUES，影响不确定 |
| C 费用表示 | **无害的表示差异**；启迪（Enlightenment）一处 Rust 内核错（读码） | 新增「实际费用」比较：逐步 460 步、连走 460×3 步、50 场 1035 步，只有 1 步不同，而且那一步是另一个原因（星费钩子，见下文）。覆盖值、Free/Set 写法、相邻修正合并都不影响实际费用 |
| G 箭位等 | **Rust 内核错** | 原版 `CardPile.AddInternal` 在射击牌入堆时自动补箭位，Rust 没有实现（读码）。连走中造成 3 次实质发散（实测）。「Compact 后手牌顺序」也是 Rust 错：原版批量变化会重排位置（读码 + 50 场实测 1 次） |
| D 新怪 RNG | **已解决** | `step-host` 把 act/map 写进静态上下文后，20 场里 D 类 6 步全部消失（实测） |

连走（`--anchor fight`，Rust 从开战自己走完整场）的结果：
- 20 场里 17 场全程实质一致。50 场里 46 场全程实质一致。
- 实质发散共 6 次，归因如下：
  - 3 次：箭位（G）；
  - 1 次：Vambrace（已知内核错 J）；
  - 1 次：Compact 的手牌顺序（G）；
  - 1 次：星费钩子缺守卫。这一次读码判断等价，见下文。
- 70 场胜负全部一致。A、B、C 三类没有引起过任何一次实质发散。

## 1. 读码结论与读取点

### A 出牌序号（`player.counters.first{Wah,Cho,Ki}PlayOrdinalThisTurn`、`semanticHistory.cardBlockGains[].playOrdinal`）

**原版（读码）**：不用序号，直接比较 CardPlay 对象引用。
- `MegaCrit.Sts2.Core.Commands/MelodyCmd.cs:48-56` 的 `IsFirstPlayThisTurn`：在 `History.CardPlaysStarted` 中找本回合、带该旋律标签、同一玩家的第一条，再判断 `FirstOrDefault(...).CardPlay == cardPlay`。
  - 调用方：ViolentChordPower.cs:23（哇 Wah）、SongPathPower.cs:27（啾 Cho）、TunePower.cs:31（叽 Ki）。
- `UnmovablePower.cs:35-37`：本回合 `BlockGainedEntry` 里排除 `e.CardPlay == cardPlay`，再 `DistinctBy(e => e.CardPlay)` 计数。

**抓取器（读码）**：`upstream/CombatSolver/src/Runtime/InCombatLiveStateCapturer.cs`
- 675-681 行：按整场、本玩家的 CardPlayStarted 从 1 编号。
- 683-694 行取本回合第一张 Wah/Cho/Ki 的**整场**序号，739-741 行写入 counters。
- 760-766、801 行：`cardBlockGains[].playOrdinal` 同样用整场序号。
- 723 行的 `cardPlaysStartedThisTurn` 是本回合计数。

**Rust（读码）**
- 写入：
  - `sts2-kernel/src/engine.rs:1129` 中 `play_ordinal = card_plays_started_this_turn + 1`，即回合内编号。
  - 计数器在 :1335 +1，回合开始在 :2833、:2841-2843 清零。
  - first_* 在 :1351-1365 只在为 0 时写入。
  - `state.rs:2275-2291` 的 `record_block_gain`（由 `commands/block.rs:74/95` 调用）推入 `(回合, 0, ord)`。
- 导入：counters 原样照抄（`snapshot.rs:1292`），`card_block_gains` 原样导入（:1424-1428）。
- **读取点**：
  - `sts2-content/src/powers/batch_n_z.rs:5830` SongPath（Cho）：`first_cho == cp.play_ordinal`
  - `batch_n_z.rs:6780` Tune（Ki）：同上，另要求 `play_index == 0`
  - `batch_n_z.rs:6907` ViolentChord（Wah）：同上
  - `batch_n_z.rs:6855-6867` Unmovable：按回合过滤后，排除 `ord == cp.play_ordinal`，再按 ord 去重计数
  - `sts2-search/src/packer.rs:4061-4063`、`:5657`：打包/哈希，只影响转置去重（推断）
  - 同类字段 `PenNib._doubleDamagePlayOrdinal`、`StretchPower._playOrdinal`、`PaelsLegion._affectedCardPlayOrdinal` 只在 Rust 内部比较。抓取器对结算中的引用直接拒绝导出（`InCombatLiveStateCapturer.PrivateState.cs:586-606`、`:935-941`），不涉及接口。

**判断**
- 读取方对编号基准敏感。四处都是「相等」或「按值去重」，依赖同一回合内的编号出自同一套规则。
- **Rust 从开战自推进：不会错**（读码）。连走 70 场实测：记账层的 A 类一直有差异，fight 模式 20 场里 firstKi 有 8 步、firstWah 有 6 步，但实质层没有一次因此发散。
- **在回合开始时导入：不会错**（读码）。导入时 first_* 为 0，读取方只看本回合的条目。turn 模式实测也没有实质发散。
- **回合中途从抓取状态导入：会错**，只在第 2 回合起、本回合首张旋律牌已打出之后。整场序号可能撞上之后某张牌的回合内序号，结果是误触发（Unmovable 则会误判翻倍）。
  - 合成实测，见 `target/lockstep/fr-a-synth/`：
    - 取真实抓取 `f17-s016`（第 2 回合，已打出一张 WAH_KI，`cardPlaysStartedThisTurn=1`），给玩家加一层 ViolentChordPower 5，再打出 WAH_KI。
    - `firstWah=2`（整场写法，对应前一回合只打了 1 张牌的情形）：触发，恐怖鳗 52→47。
    - `firstWah=1`（回合内写法）：不触发，52。
    - `firstWah=12`（这一步实际抓到的值）：不触发，52。
  - 20 场逐步对拍里没有自然出现这种碰撞，也没有带这几个能力的场景。
- **定性：接口约定不一致**。两边单独看都对原版自洽。统一基准即可修：抓取器改成回合内编号，或 Rust 改成整场编号。已记入 `docs/KNOWN-ISSUES.md` 的「接口约定问题」一节。
- 仍保持为差异，没有降级：它能改变结果。

### B 伤害记录（`damageHistory`）

**原版（读码）**
- 追加：`CombatHistory.DamageReceived`（CombatHistory.cs:79），在 `CreatureCmd.Damage` 的 `ApplyDamageResults` 之后追加。
- 顺序：按目标逐个处理，同一目标内按 `DamageResults.AllResults()`（DamageResults.cs:24-39）的顺序，即原目标 → blockRedirect → preBlockRedirect → unblockedRedirect。所以先记玩家，再记 Osty。
- dealer：Wither、Toxic、Burn、Decay、Regret 调 `CreatureCmd.Damage(ctx, Owner.Creature, …, this, null)`，该重载（CreatureCmd.cs:100-102 → :121）把 dealer 设为 `cardSource.Owner.Creature`，即玩家。

**抓取器（读码）**：InCombatLiveStateCapturer.cs:143 取全部条目，按原顺序在 :276-296 生成，:383 写入。

**Rust（读码）**
- 写入：`sts2-kernel/src/commands/damage.rs`。
  - 结果的压入顺序是 :684（格挡前转移）、:770（Osty 承伤），最后 :801 才是原目标。
  - :804-822 统一写入历史；:595 是无转移的快路径。
- 自伤牌在 `sts2-content/src/cards/colorless_special.rs` 约 520-570 行调 `damage_targets(.., dealer=None, card=Some)`。
- **读取点**（没有一处按顺序取值）：

  | 位置 | 用途 |
  |---|---|
  | `cards/ironclad.rs:292` | `lost_hp_this_turn`，查是否存在 |
  | `cards/ironclad.rs:304` | `count_unblocked_hp_loss_hits`，计数 |
  | `relics/batch_a_m.rs:2064` | 情感芯片，查是否存在 |
  | `cards/colorless_special.rs:1231` | 计数；条件是 dealer 为己方且不是自己、承伤者为敌人 |
  | `cards/regent.rs:577` | 计数；条件是 dealer == owner、承伤者为敌人 |
  | `state.rs:6003` | `compact_prior_turn_history`，按回合裁剪 |
  | `sts2-search/src/packer.rs:3171` | 按序序列化 |
  | `sts2-search/src/packer.rs:7048` | 哈希，只取计数 |
  | `sts2-search/src/coordinator.rs:1367` | 复制 |

**判断**
- **顺序**：Rust 相对原版是反的，但所有读取方都对顺序不敏感（读码）。连走实测：20 场 fight 模式里 B 类有差异的步约 76 步，规范化之前从未伴随实质发散。
  - 定性：无害的表示差异。已在 `canonical.rs` 里把 `damageHistory` 当多重集比较（排序后比），见第 5 节。
  - 顺序本身仍记入 KNOWN-ISSUES，影响判断为「大概率无影响」。
- **dealer 为空**：Rust 内核错（读码）。上表两处读 dealer 的地方都要求承伤者是敌人，玩家自伤条目本来就不会被选中，所以历史这一层不受影响。伤害结算中按 dealer 分发的钩子是否受影响，没有逐个核对。
  - 连走实测：20 场 21 步、50 场 56 步出现这一处，都没有伴随实质发散。
  - 仍保持为差异，记入 KNOWN-ISSUES，影响判断为「不确定」。
- 中途导入时，抓取器保留了原版的顺序和 dealer，不会出错。Rust 自推进只是记录不同，按现有读取方不会算错。
- `damageHistory[].cardSourceHandle` 的悬空引用（`?card#…`）是上一轮的 L 类：Rust 不导出已移除的牌。没有读取方读 cardSource。

### C 费用覆盖与本地修正

**原版（读码）**
- 数据结构：`CardEnergyCost._localModifiers`（CardEnergyCost.cs:25）。
- 求值：`GetWithModifiers`（:94-121）从 `_base` 出发逐条修正：Absolute 取 Amount，Relative 取 cur+Amount，reduceOnly 时取 min；然后走全局 `Hook.ModifyEnergyCostInCombat`，最后 max 0。
- 过期：`EndOfTurnCleanup`（:333）、`AfterCardPlayedCleanup`（:343）；EndOfCombat 不清。
- 原版没有 Free 种类：`SetToFreeThisCombat`（CardModel.cs:1407）就是 `SetThisCombat(0)`。

**抓取器（读码）**
- :457-476 把 (Type, Expiration) 映射成 kind 字符串，不会产出 Free*。
- :546 写 modifiers。
- :551-553 三个 `temporaryCostOverride*` 恒写 null。

**Rust（读码）**
- 计费只有 `sts2-kernel/src/ordering.rs:11` 的 `resolve_local_energy_cost_card` 一处，只读 `local_energy_modifiers`。
- 写入点同时写覆盖值和修正，例如 colorless_special.rs:3570/3587、necrobinder.rs:258、defect.rs:181/229。
- `push_local_energy_modifier`（state.rs:1099-1112）会合并相邻、同种、非 reduceOnly 的相对修正。
- `temp_cost_override_*` 的读者都不参与计费：
  - 回合末脏标记：state.rs:2765、:3539，engine.rs:2707、:2734、:2796；
  - 清理：engine.rs:1316、:2739；
  - 升级压值：commands/card.rs:357-369；
  - 判空：state.rs:1180；
  - 打包/哈希：packer.rs:2287-2383、:5594-5621。
- 导入时覆盖值取 DTO 的 null，modifier 原样压入（snapshot.rs:1006、:1056）。

**实测（新增「实际费用」比较）**
- Rust 侧：`step-host` 的 `derived.costs` 按牌堆列出每张牌的 `resolve_energy_cost`（含全局钩子）与 `resolve_star_cost`。
- 真游戏侧：在同一时刻现算 `EnergyCost.GetWithModifiers(CostModifiers.All)` 与 `GetStarCostWithModifiers()`。
- 只比 5 个战斗牌堆里两边同位置、同 ID 的牌。
- 结果：

  | 模式 | 比较步数 | 费用不同的步 |
  |---|---|---|
  | 逐步 20 场 | 460 | 1 |
  | turn 20 场 | 460 | 1 |
  | fight 20 场 | 460 | 1 |
  | fight 50 场 | 1035 | 1 |

  四次都是同一步 `f09-s010`，原因是星费钩子缺守卫，与 C 类无关，见第 4 节。

**判断**
- 覆盖值、`FreeThisCombat` 对 `SetThisCombat 0`、两条 `AddUntilPlayed` 合成一条：实际费用和过期时机都等价（读码 + 实测）。
  - 中途导入和自推进都不会因此算错。
  - 定性：无害的表示差异，已降级，见第 5 节。
- 启迪（Enlightenment）：Rust 只对费用大于 1 的牌加非 reduceOnly 的覆盖；原版对全部手牌加 reduceOnly 修正（Enlightenment.cs:16-25，读码确认）。
  - 眼下实际费用相同。读码推演出几种会分叉的情形，没有实测到。
  - 这是 Rust 内核错，已记入 KNOWN-ISSUES，影响判断为「不确定」。

### G 箭位（`player.arrows`）与 Compact 后的手牌顺序

**箭位**
- 原版（读码）：
  - 数据结构是 `PlayerCombatState._arrows: List<ArrowSlot>`，状态只有 Retrieved / Away 两种。开战按 `BaseArrowSlotCount` 创建，愚者为 1，其他角色为 0。
  - **`CardPile.AddInternal`（CardPile.cs:106-111）**：战斗中带 `CardTag.Shoot` 的牌加入任一战斗牌堆，且基础箭位为 0、当前没有箭位时，`ArrowCmd.GainArrowSlot`。
  - 所以非愚者角色牌组里有射击牌时，回合结束弃手牌、Reboot 洗回之后就会多出一个箭位。
- 抓取器（读码）：InCombatLiveStateCapturer.cs:246-248，如实逐个写 `Status`。
- Rust（读码）：
  - 唯一写入点是 `commands/arrow.rs:9` 的 `gain_arrow_slot`，唯一调用者是 Quiver（fool.rs:1048）。没有入堆补位。
  - 读取点：arrow.rs:15-25（选箭）、:75/148/162/261（射出、钉入、回收）、fool.rs:464/1060（改状态）、fool.rs:574（有箭得 2，否则得 1）、packer.rs:2739-2781。
- **定性：Rust 内核错，会改变战斗结果**。连走实测 3 次实质发散：

  | 步 | 情形 | 原版 | Rust |
  |---|---|---|---|
  | f02-s008 | Defect，Reboot 之后打出 Trick Shot | 射箭，鳗 19→7，获得 ImpaledPower，多抽 2 张 | 无箭可射 |
  | f09-s015 | Regent，结束回合后打出 Blossom Shot | 同类 | 同类 |
  | f10-s014 | Necrobinder，Scourge 之后打出 Foolish Shot | 同类 | 同类 |

  逐步模式里只表现为 `player.arrows` 的未分层差异（20 场 4 步），因为每步都把真游戏的箭位导进了 Rust。

**Compact**
- 原版（读码）：`Compact.cs:46` 一次调用批量 `CardCmd.Transform(list, null)`。批量版（CardCmd.cs 约 406-430 行）逐张取下标后立即移除，按（牌堆、下标）排序后插回，第二张起的新牌位置前移。
- Rust（读码）：`defect.rs:613` 逐张原位 `transform`。
- 50 场实测（`f17-s038`，压缩+，手牌两张伤口中间隔着 3 张牌）：原版 `[…, FUEL+, MY_SHINIES+, FOOLISH_SHOT, FUEL+, DEFEND_FOOL, …]`，Rust `[…, FOOLISH_SHOT, DEFEND_FOOL, FUEL+, …]`。
- 定性：Rust 内核错，影响判断为「不确定」：牌的集合相同，只是位置不同。已记入 KNOWN-ISSUES。

## 2. D 的处理：`sts2 step-host`

- 位置：`sts2-cli/src/step_host.rs`。
- 请求是 `step` 的超集，可另带 `actIndex/mapCol/mapRow`。
- 做法照 `sts2-ffi/src/host_wire.rs` 约 1622-1628 行：导入后写进 `static_ctx`，再执行动作、导出。
- 三项都省略时，与 `sts2_combat_rs::step_oracle_json` 输出相同（单元测试 `without_context_matches_step`，用真实根状态比对）。
- 对拍器默认改用它，每场传开战时 `CaptureHostMetadata` 的三个值。
- 实测：
  - 上一轮 D 类的复现包 `m3-20/repro/creatures._.monster.rng.s0/f01-s025` 用 `step-host`（actIndex=1）重跑，RNG 差异消失，只剩 1 处 A 类。
  - 20 场逐步：`--step-cmd step` 时，`creatures.*.monster.rng.s0..s3` 各 6 步，有差异的步共 110，与上一轮逐项相同。
  - 改用 `step-host` 后，这 4 类为 0，有差异的步降到 107。
- 连走时，`replay` 每次请求都重新导入对齐状态并写入上下文，所以整场都有效。
- 没有覆盖到的依赖：
  - `card.rs:278` 把 `act_index` 写进新加入牌组的牌的 `floor_added_to_deck`；
  - `relics/batch_a_m.rs:885-894` 读 act/map。
  
  这两处现在也能拿到正确值，但本轮没有专门验证。

## 3. 三种模式的结果

| 标签 | 模式 | 总步数 | 比较状态 | 只比结局 | 跳过 | 有差异的步 | 记账层有差异 | 实质层有差异 | 未分层有差异 | 发散的场 | 首次实质发散的步 |
|---|---|---|---|---|---|---|---|---|---|---|---|
| `fr-base-oldstep` | step + 旧 `sts2 step`（复核） | 480 | 460 | 20 | 0 | 110 | 95 | 7 | 12 | 6 | — |
| `fr-step-20` | step | 480 | 460 | 20 | 0 | 76 | 63 | 2 | 12 | 2 | s5、s10 |
| `fr-turn-20` | turn | 480 | 460 | 20 | 0 | 182 | 171 | 4 | 22 | 3 | s5、s8、s10 |
| `fr-fight-20` | fight | 480 | 460 | 20 | 0 | 291 | 279 | 5 | 59 | 3 | s5、s8、s10 |
| `fr-fight-20-reimport` | fight，`--chain reimport` | 480 | 460 | 20 | 0 | 291 | 279 | 5 | 59 | 3 | s5、s8、s10 |
| `fr-fight-50` | fight | 1085 | 1035 | 50 | 0 | 608 | 594 | 6 | 103 | 4 | s5、s8、s10、s38 |

- 全部 `fights_ended_early=0`、`capture_fail=0`、`rust_import_fail=0`、`map_fail` 为 0。跳过 0 步。选牌映射：20 场 53 步，50 场 62 步。
- 胜负：每个模式下都没有结局不一致的场。
- `fr-base-oldstep` 用的是改动规范化之前的二进制。`fr-step-20` 及其后各行用的是新规范化与新忽略名单（见第 5 节），所以有差异的步数不能与第一行直接相减。
  - 同一套规范化下的对照：改规范化之前跑的 `fr-step-20b` 有差异 107 步。
- 「实质层有差异的步」在 step 模式下，每步都是一次「发散」，随后立刻重新对齐。
- 连走模式里，每次实质发散之后重新对齐，统计继续（「对齐恢复」）：
  - fight 20 场：对齐恢复 5 次；
  - fight 50 场：对齐恢复 6 次；
  - turn 20 场：回合开始对齐 77 次，对齐恢复 4 次。
- **fight 模式每场首次实质发散**：
  - 20 场：17 场全程一致。
    - f02：s8 t1，箭位；
    - f09：s10 t1，星费钩子；
    - f10：s5 t2，Vambrace。
  - 50 场：46 场全程一致。上述 3 场之外，f17 在 s38 t9 发散（Compact）。
  - 发散之后再次发散的：f09 s15（箭位，对齐后第 4 步）、f10 s14（箭位，对齐后第 8 步）。
- `replay` 与 `reimport`（Rust 每步导出再导入自己的状态）的 20 场结果逐项相同：Rust 自身导出→导入在这批场景里不丢信息（实测）。
- 耗时：20 场每个模式 29–56 s，50 场 57 s。

## 4. 实质发散的分类与归因

先排除对拍器自身的问题。
- 映射失败 0 次。
- 6 次发散的 R_k 与 S_k 在上一步的比较里实质层都一致：只有记账层或未分层的差异，例如箭位。
- 每个复现包里，动作的牌 ID、目标都与真游戏一致。

| 类别 | 次数（fight 50 场） | 归因 | 依据 |
|---|---|---|---|
| 射击牌没有箭可射（生命、ImpaledPower、抽牌） | 3 | **Rust 内核错**：缺少 `CardPile.AddInternal` 的自动补箭位 | 读码见 G 类。复现包 `fr-fight-20/repro/subst/creatures._.currentHp/f02-s008/`：R_k 箭位 `[]`，S_k 为 `[Retrieved]`，结果原版射出箭位（`Away`） |
| 格挡（Vambrace） | 1 | **Rust 内核错**，已知（KNOWN-ISSUES 护臂）：空牌柄导入成 0 | `f10-s005`。注意：从开战时的抓取状态导入也会触发，因为 S_0 里同样是空柄。KNOWN-ISSUES 原条目说的「Rust 自己从开战推进时不受影响」，指的是用场景建局，不包括导入抓取状态 |
| 手牌顺序（Compact） | 1 | **Rust 内核错**：批量变化的插回位置 | 读码见 G 类。复现包 `fr-fight-50/repro/subst/player.hand___.cardId/f17-s038/` |
| 实际费用（星费 -1 对 0） | 1 | **Rust 与原版不同，读码判断等价** | 原版 `Hook.ModifyStarCost`（Hook.cs:2117-2122）在 `originalCost < 0` 时不调监听者；Rust `hooks.rs:5571` 没有这个守卫，辉煌围巾第 5 张让无星费的牌变成 0。Rust 读星费的 5 处都取 `max(0)` 或判断 `>0`，所以结果相同。`f09-s010`，`meta.json` 的 `CostDetails` 列出 8 张牌 `rust=E0/S0 live=E0/S-1`。已记入 KNOWN-ISSUES，影响判断为「大概率无影响」。没有为它改规范化，仍保持为差异 |

新追加到 `docs/KNOWN-ISSUES.md` 的条目：
- 内核错误 6 条：
  - 射击牌自动补箭位；
  - 压缩 Compact；
  - 星费修正钩子；
  - 自伤牌的伤害来源；
  - 伤害记录的追加顺序；
  - 启迪 Enlightenment。
- 「抓取器与内核的接口约定问题」一节 1 条：出牌序号的编号基准。

## 5. 降级与规范化

| 字段 | 处理 | 理由 | 实测影响 |
|---|---|---|---|
| `**.temporaryCostOverrideThisTurn` / `…ThisTurnOrUntilPlayed` / `…ThisCombat` | 加进 `ignore.txt` | 天生不可比：抓取器恒写 null（:551-553），只有 Rust 写。计费不读它们（读取点见 C 类）。实际费用由对拍器另行比较 | 按 ThisCombat / ThisTurnOrUntilPlayed / ThisTurn 计：逐步 20 场 25 / 20 / 1 处，fight 20 场 249 / 69 / 1 处，fight 50 场 327 / 177 / 1 处 |
| `localEnergyModifiers` | 改 `canonical.rs`：`canon_energy_modifiers` | ① amount 为 0 的 `Free*` 写成同过期时机的 `Set*`：Rust 中这几对 kind 的 `is_absolute`、`clears_after_play`、`clears_at_end_of_turn` 相同（sts2-types/src/ids.rs:225-262），原版 SetToFreeThisCombat 就是 SetThisCombat(0)。② 相邻、同 kind、非 reduceOnly 的相对修正合并（求和，和为 0 去掉）：与 Rust 的 `push_local_energy_modifier` 规则一致，原版逐条相加满足结合律，同 kind 即同一过期时机，升级压值只动绝对修正。两边都做这一步 | 单元测试 `energy_modifiers_free_equals_set_zero_and_adjacent_adds_merge` |
| `damageHistory` | 改 `canonical.rs`：按条目内容排序后比较（多重集） | Rust 读取方都不依赖顺序（B 类读取点）。dealer、伤害值等内容差异照报 | 单元测试 `damage_history_is_a_multiset_but_content_still_counts`。逐步 20 场有差异的步 107 → 76 |

不降级、仍保持为差异的：
- A 类：能改变结果；
- B 类 dealer 为空：Rust 错；
- `floorAddedToDeck`（E 类）、`keywordsAddedFromOutside`（F 类）、`cloneOfHandle`/`deckCardHandle`：这一轮没有深查；
- 箭位：Rust 错；
- 星费 -1 对 0：拿不准，宁可留着。

规范化之后，step、turn、fight 三个模式（20 场）的实质发散事件与规范化之前（`fr-{step,turn,fight}-20b`）逐条相同（按场、步、类比对）：规范化没有掩盖实质差异，只减少了记账层的噪声。

## 6. 局限

- 场景只来自上游模糊测试生成器（种子 4026），动作只取 HotKernel 选得出来的。20 场里没有 ViolentChord/SongPath/Tune/Unmovable 这几个能力，所以 A 类的「中途导入误触发」只有合成实测。
- 实际费用只比两边同位置、同 ID 的牌；X 费牌只比是不是 X。真游戏一侧调了 `Hook.ModifyEnergyCostInCombat`/`ModifyStarCost`：这两个是查询型钩子，推断没有副作用，对拍主线的状态戳自检也没有报错。
- 结局步只比胜负。
- 连走时动作仍由 HotKernel 按真游戏状态选，Rust 只是跟着走。发散之后重新对齐，所以「每场一致到第几步」只统计到首次发散。
- `offPileCards` 仍整体忽略。
- 50 场只跑了 fight 模式，step 与 turn 模式只跑了 20 场。
- 结果目录里，`fr-step-20` 在本轮被重跑覆盖过一次：首跑与 `fr-step-20b` 等价，只差 CostDetails 字段。其余目录都是新标签，上一轮的 `m3-20` 等都没有动。
