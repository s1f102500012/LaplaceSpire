# 战斗钩子覆盖对照审计（2026-11-30）

对象：《杀戮尖塔 2》v0.114.0 里每个实体类（卡牌、能力、遗物、药水、怪物、充能球、附魔、苦痛、恐惧模式领域、运行模型）重写的战斗钩子，对照 Rust 内核里该实体的钩子掩码和处理代码。真值是本机 `sts2.dll` 的反编译源码（`.local/decompiled/`）。只查、只记录，内核未改。

结论：查出 142 条三方不一致，全部逐条读过两边源码。确认 `真实缺失` 1 条（遗物 GhostSeed 的 `AfterCardEnteredCombat`），影响很窄；其余 141 条里，原版只做界面、动画、显示、战斗外或多人专用的事的 116 条（`无需实现`），Rust 换了个钩子点或内联在引擎里实现了同样效果的 25 条（`等价实现`）。上一轮数值对照没有覆盖的「时机漏实现」，在标准单人模式下基本不存在。

## 复现

```bash
python3 tools/audit_hooks.py .local/decompiled .            # 汇总
python3 tools/audit_hooks.py .local/decompiled . --verbose  # 列出每条标记及两边位置
python3 tools/audit_hooks.py .local/decompiled . --category relics
```

- 明细写到 `target/hooks-audit/<类别>.json`（每个实体的游戏重写集合、Rust 有效掩码、Rust 处理集合、生成表掩码，以及每条标记），钩子映射表写到 `target/hooks-audit/hooks.json`。
- 人工结论在 `tools/hooks_audit_reviewed.tsv`（类别、实体、游戏钩子名、标记类型、结论、依据）。脚本按这张表给标记打上结论，没登记的显示 `unreviewed`；表里已经对不上任何标记的行会以 `stale` 列出。改了内核或换了游戏版本后重跑，只需看新冒出来的 `unreviewed`。
- 标记类型：`A` 游戏重写了、Rust 掩码和处理代码都没有；`B` Rust 有处理代码但掩码没有；`C` 掩码有但没有处理代码；`D` Rust 处理了游戏类没重写的钩子；`U` 游戏重写了一个 Rust 没有对应 `HookSlot` 的战斗钩子。
- 结论五种：`真实缺失`、`等价实现`、`无需实现`、`脚本误报`、`无法判断`。

## 分发是否按掩码过滤

**是。正常分发路径里，掩码没有的槽，处理代码不会被调用。** 依据：

- 掩码来源：`sts2-content/src/lib.rs:66` 的 `CONTENT_TABLES` 在启动时把每个实体的掩码收进表里，`listener_hook_mask`（`lib.rs:1994`）和 `hook_mask_tables`（`lib.rs:1934`）都从这张表取。
- 收集监听者：`sts2-kernel/src/hooks.rs:22` `collect_creature_listeners_for_mask` 和 `:1180` `collect_combat_only_listeners_for_mask` 先比类别总掩码，再逐个实体比 `intersects(mask)`，不含该槽的实体不会进入监听列表；缓存路径按槽位的监听者位图（`slot_listener_mask`）取，同样来自掩码。
- 单个监听者分发：`hooks.rs:1755` `dispatch_if_active` 在调用前检查 `mask.contains(slot)`。能力生命周期钩子 `before_power_applied` / `after_power_applied` / `after_power_removed`（`hooks.rs:4987` 起）先查该能力掩码有没有 `BeforeApplied` / `AfterApplied` / `AfterRemoved`。
- `sts2-content/src/lib.rs` 里的快速路径（伤害、格挡、出牌等 `*_cached`）也只遍历按槽位掩码筛出的监听者，其中对力量、活力等的内联计算在 debug 构建下与逐实体分发结果互相断言。

绕过掩码、在内核通用代码里按实体 ID 特判的地方，本次碰到三处：`hooks.rs:4661` 对 MinionPower 直接返回「死亡不致命」、`engine.rs:1420` 和 `hooks.rs:2369` 对遗物 HistoryCourse 直接读写私有字段。这三处正好对应全部 3 条 B 类（见下）。

另外两处死代码：`HookSlot::AfterCardOwnerChanged` 在 `sts2-kernel` 里没有任何派发（脚本全文检索确认），挂在它上面的 SwordSagePower 处理永远不会执行；`hooks.rs:6296` `should_disappear_from_doom` 没有调用方，所以 `ShouldDisappearFromDoom` 槽上的 WaterfallGiant、TestSubject 处理也不会执行。两处都不影响结果（原版这个属性只用于厄运死亡动画）。

**掩码不全来自生成表。** `generated_ids.rs` 的表只是起点，内容包又改了一部分：能力 N–Z、遗物 N–Z、药水、怪物、充能球的掩码在各自文件里手写；能力 A–M 给临时能力加 `BeforeApplied`、给 6 种能力加 `AfterApplied`、4 种加 `AfterRemoved`，给 CrueltyPower / DebilitatePower 加易伤、虚弱倍率槽（`powers/batch_a_m.rs:21`）；卡牌 HeavyShot 整行换掉，Bombardment、ParticleWall、ShiningStrike 各加一位（`cards/fool.rs`、`cards/regent.rs`）。附魔、苦痛、领域、运行模型的掩码由函数返回（`orbs_enchantments_afflictions.rs:341`、`:819`，`dread_blitz.rs:250`、`:627`）。脚本按这些规则还原「有效掩码」再比较；有效掩码与生成表不同的实体：卡牌 4、能力 46、遗物 15、怪物 16。手写掩码去掉的位，全部是原版只做显示或动画的钩子（就是下面的 A 类）。

## 钩子映射与分类

游戏侧钩子取自 `AbstractModel` 与 `PowerModel` 的全部 `public virtual` 方法（去掉 `CompareTo`、克隆、多人数值缩放等非钩子），共 196 个；另加 3 个 Rust 当钩子槽处理的伪钩子：`VulnerablePower` / `WeakPower` 按方法名直接调用的 `ModifyVulnerableMultiplier`、`ModifyWeakMultiplier`（非虚方法，只有 CrueltyPower、DebilitatePower、PaperPhrog、PaperKrane 定义），以及 `MonsterModel` 的属性 `ShouldDisappearFromDoom`。合计 199 个。分发处是 `MegaCrit.Sts2.Core.Hooks.Hook` 的静态方法，按固定顺序遍历 `combatState.IterateHookListeners()` 或 `runState.IterateHookListeners()`；脚本从中读出每个钩子由哪个分发方法、用哪种状态调用（写在 `hooks.json`）。

Rust `HookSlot` 共 139 个。

| 类别 | 数量 | 内容 |
|---|---|---|
| 同名映射到 `HookSlot` | 136 | 战斗内钩子，名字一致（含 3 个伪钩子） |
| 改名映射 | 1 | `TryModifyStarCost` → `TryModifyStarCostInCombat` |
| 战斗内、Rust 没有对应槽 | 13 | 见下表 |
| 战斗外（排除） | 49 | 见下文 |
| 只在 Rust 有的槽 | 2 | `AfterCardGenerated`（内核在生成卡牌时派发）、`AfterCardOwnerChanged`（内核从不派发） |

战斗内钩子共 150 个（136 + 1 + 13）。没有战斗外钩子占用 `HookSlot`。

战斗内、Rust 没有对应槽的 13 个钩子，以及 v0.114.0 里谁重写了它们（全目录检索）：

| 游戏钩子 | 重写它的实体 | 结论 |
|---|---|---|
| `BeforeCardAutoPlayed` | 只有成就类 | 不涉及 |
| `AfterDamageReceivedLate`、`BeforeHandDrawLate`、`ModifyHandDrawLate`、`ShouldAfflict`、`ShouldAllowTargeting`、`ShouldPayExcessEnergyCostWithStars` | 无 | 不涉及 |
| `AfterModifyingDamageAmount` | IntangiblePower、SlowPower | 都只 `Flash()` |
| `AfterModifyingGoldGained` | BowlerHat、Ectoplasm | 都只 `Flash()` |
| `AfterPreventingDraw` | Fiddle | 只 `Flash()` |
| `AfterModifyingPowerAmountGiven` | SneckoSkull | 只 `Flash()` |
| `ModifyShuffleOrder` | 附魔 PerfectFit | Rust 用 `enchantment_modify_shuffle_order` 实现（`orbs_enchantments_afflictions.rs:373`） |
| `ShouldPowerBeRemovedAfterOwnerDeath` | 6 种能力 | Rust 用 `PowerStaticFlags::REMOVE_AFTER_OWNER_DEATH` 标志位，在 `commands/creature.rs:470` 读，6 种都对上 |

战斗外的 49 个钩子，按触发场合分：地图与幕切换 9（`Before/AfterActEntered`、`AfterMapGenerated`、`ModifyGeneratedMap(Late)`、`ModifyUnknownMapPointRoomTypes`、`ModifyOddsIncreaseForUnrolledRoomType`、`ShouldProceedToNextMapPoint`、`ShouldAllowFreeTravel`），事件 2，进房间 1（`BeforeRoomEntered`，在战斗创建前），奖励与宝箱 16，商店 7，休息处 8（含 2 个提示文字），永久牌组 5（`AfterAddToDeckPrevented`、`TryModifyCardBeingAddedToDeck(Late)`、`ShouldAddToDeck`、`BeforeCardRemoved`），纯动画 1（`AfterTargetingBlockedVfx`）。依据是钩子参数和调用处：它们都由 `IRunState` 版本的分发方法在战斗外调用，或参数是地图、奖励、商品、休息处选项、永久牌组。完整列表和每个的理由在 `tools/audit_hooks.py` 的 `OUT_OF_COMBAT`。

计入比较、但需要说明的边界钩子：`AfterRoomEntered` 与 `AfterGoldGained` 由运行状态分发（战斗房间里在开战时触发，Rust 有槽）；`AfterCombatVictory` / `AfterCombatEnd` 在战斗结束时触发，常见的只是重置状态或加奖励，这类重写在复核时判为 `无需实现`。

多人模式：没有哪个钩子只在多人下触发，但有些实体只在多人下有意义。本次标出的里面有 3 处：CoveredPower 只来自 `MultiplayerOnly` 卡 Intercept，TankPower 只来自 `MultiplayerOnly` 卡 Tank，`MultiplayerScalingModel` 在单人下返回 1。

不在比较范围：成就（`Models.Achievements`）、徽章（`Models.Badges`）只做统计；自定义模式修饰符（`Models.Modifiers`，17 个）Rust 没有对应枚举。其中 Murderous（开战与生物加入时全体加 3 力量）、Hoarder 有战斗内效果，只在自定义模式出现。游戏里有、Rust 枚举里没有的实体类：各类 `Deprecated*` 占位、`VakuuCardSelector`、四个 `Temporary*Power` 抽象基类（其重写由子类继承，已计入子类）、怪物 `DecimillipedeSegment`（三节的基类，已计入）与 `Architect`、`BigDummy`、`TheAdversaryMk*`、测试用怪物，均未重写战斗钩子（`DecimillipedeSegment` 除外，已计入子类）。

恐惧模式领域的基类 `DominionModel` 自己重写 `AfterRoomEntered` / `AfterCreatureAddedToCombat` / `BeforeCombatStart`，转发到受保护虚方法 `AfterEnemiesEnteredCombat` / `AfterPlayersEnteredCombat`。脚本把子类重写这两个受保护方法折算成对应的三个钩子，基类本身的转发不计；这样 12 个领域全部三方一致。

## 统计

「有战斗钩子」= 游戏重写、Rust 掩码、Rust 处理三者至少一个非空。「三方一致」= 有战斗钩子且没有任何标记。

| 类别 | 实体数 | 有战斗钩子 | 三方一致 | 有标记的实体 | A | B | C | D | U | 人工复核 | 真实缺失 | 等价实现 | 无需实现 | 脚本误报 | 无法判断 | 未复核 |
|---|---|---|---|---|---|---|---|---|---|---|---|---|---|---|---|---|
| 卡牌 | 717 | 33 | 28 | 5 | 0 | 0 | 2 | 3 | 0 | 5 | 0 | 3 | 2 | 0 | 0 | 0 |
| 能力 | 303 | 295 | 253 | 42 | 33 | 1 | 16 | 3 | 8 | 61 | 0 | 11 | 50 | 0 | 0 | 0 |
| 遗物 | 315 | 216 | 184 | 32 | 19 | 2 | 16 | 2 | 4 | 43 | 1 | 4 | 38 | 0 | 0 | 0 |
| 药水 | 67 | 1 | 1 | 0 | 0 | 0 | 0 | 0 | 0 | 0 | 0 | 0 | 0 | 0 | 0 | 0 |
| 怪物 | 112 | 20 | 1 | 19 | 25 | 0 | 0 | 3 | 0 | 28 | 0 | 3 | 25 | 0 | 0 | 0 |
| 充能球 | 5 | 0 | 0 | 0 | 0 | 0 | 0 | 0 | 0 | 0 | 0 | 0 | 0 | 0 | 0 | 0 |
| 附魔 | 22 | 10 | 7 | 3 | 1 | 0 | 0 | 2 | 1 | 4 | 0 | 4 | 0 | 0 | 0 | 0 |
| 苦痛 | 7 | 1 | 1 | 0 | 0 | 0 | 0 | 0 | 0 | 0 | 0 | 0 | 0 | 0 | 0 | 0 |
| 领域（恐惧模式） | 12 | 12 | 12 | 0 | 0 | 0 | 0 | 0 | 0 | 0 | 0 | 0 | 0 | 0 | 0 | 0 |
| 运行模型 | 3 | 1 | 0 | 1 | 1 | 0 | 0 | 0 | 0 | 1 | 0 | 0 | 1 | 0 | 0 | 0 |
| **合计** | 1563 | 589 | 487 | 102 | 79 | 3 | 34 | 13 | 13 | 142 | 1 | 25 | 116 | 0 | 0 | 0 |

A–U 五列和五种结论都按标记条数计（一个实体可以有多条），142 = 79 + 3 + 34 + 13 + 13 = 1 + 25 + 116。

142 条标记全部逐条读过两边源码，没有剩下未复核的。「三方一致」的 487 个实体是脚本自动判定，没有逐个看；从其中自动一致的 921 个（实体，钩子）对里按固定种子抽了 20 对，核了其中 10 对的 Rust 位置，都落在对应实体的匹配臂里。

药水、充能球钩子少的原因：原版 67 种药水只有 FairyInABottle 重写战斗钩子（`ShouldDie`、`AfterPreventingDeath`，Rust 一致）；5 种充能球不重写 `AbstractModel` 钩子，被动与激发走 `OrbModel` 自己的方法，Rust 也走 `orb_passive` / `orb_evoke`，不在本次比较范围。

## B 类：处理代码不可达（3 条，全部复核）

| 实体 | 钩子 | 结论 | 依据 |
|---|---|---|---|
| MinionPower | `ShouldOwnerDeathTriggerFatal` | 等价实现 | 掩码没有这一位，`powers/batch_a_m.rs:111` 的臂不会被调用；但 `sts2-kernel/src/hooks.rs:4661` 在分发前对带 MinionPower 的生物直接返回 false，效果相同 |
| HistoryCourse | `AfterCardPlayed` | 等价实现 | `relics/batch_a_m.rs:2621` 的记录逻辑不可达；同样的私有字段读写内联在 `sts2-kernel/src/engine.rs:1420`（出牌结束时） |
| HistoryCourse | `AfterCombatEnd` | 等价实现 | `relics/batch_a_m.rs:2670` 不可达；重置内联在 `sts2-kernel/src/hooks.rs:2369` `after_combat_end` |

开发脚本过程中还出现过 ReaperFormPower、ThornsPower、Tainted、MadScience、VulnerablePower、WeakPower 等 B 类，都是归属错误（多实体臂里的 `HookSlot::X if p.id == PowerId::Y` 守卫、比较的是别的能力、调用通用分发函数），已在脚本里修正，不再出现，也不进 TSV。

## `真实缺失` 清单

| 实体 | 钩子 | 原版做了什么 | Rust 位置 | 影响判断 |
|---|---|---|---|---|
| GhostSeed（遗物，商店稀有度，单人可遇到） | `AfterCardEnteredCombat` | 战斗中途新进入战斗的基础打击 / 防御（自身没有虚无时）获得虚无 | 无。掩码有这一位（来自生成表），`relics/batch_a_m.rs:2471` 只处理 `AfterRoomEntered`（开战时给已有牌加虚无） | 只在特定组合下有影响。复制牌会保留虚无（`CardModel.DeepCloneFields` 复制本地关键词），v0.114.0 里也没找到在战斗中新生成基础打击 / 防御的效果，所以标准单人模式下大概率碰不到 |

## 等价实现（25 条）

- 能力：InsatiableDominionPower 的 `AfterApplied` / `AfterSideTurnStart` 只刷新显示用的伤害值 `2 + 回合数`，Rust 在 `AfterSideTurnEndLate` 里直接算 `2 + turn_number`（`powers/batch_a_m.rs:4107`）。6 种 `ShouldPowerBeRemovedAfterOwnerDeath` 走标志位（ReattachPower 保留标志位，但用 `ShouldPowerBeRemovedOnDeath` 臂对自己返回 false，结果相同，因此另有 1 条 D）。SmoggyPower 用 `BeforeCardPlayed` 记一个布尔，代替原版查询出牌历史。MinionPower 见 B 类。
- 遗物：HistoryCourse 见 B 类；Toolbox 在 `BeforeCombatStart` / `AfterCombatEnd` 重置 Rust 自己加的状态字段。
- 卡牌：HeavyShot 的瞄准倍率原版在 AimPower 里调卡牌方法，Rust 放在卡牌臂；ParticleWall、ShiningStrike 原版用非钩子虚方法 `GetResultLocationForCardPlay`，Rust 做成钩子槽。
- 怪物：BattleFriendV1–V3 的 `AfterSideTurnEnd`，Rust 把 BattlewornDummyTimeLimitPower 的逃跑拆成「能力置标志、怪物执行逃跑」两步。
- 附魔：Goopy 的 `AfterCardPlayed`（层数 +1）放在 `enchantment_on_play`（`orbs_enchantments_afflictions.rs:588`），与原版一样在卡牌效果之后、每次打出各一次；Goopy、Nimble 的 `ModifyBlockAdditive` 对应原版非钩子虚方法 `EnchantBlockAdditive`；PerfectFit 见上表。

## 无需实现（116 条）

- 只做界面的：`Flash()`、状态灯（`RelicStatus`）、显示数值、提示文字变量、特效与形态视觉、怪物死亡音乐参数与动画、生物节点位置与缩放。能力 A 类 33 条中的 32 条、遗物 A 类 19 条全部、怪物 A 类 25 条全部、多数 C 类都是这种。
- 战斗外的：RoyaltiesPower、HeistPower、ForbiddenGrimoirePower 在战斗结束时加奖励；BingBong、SpoilsMap 对永久牌组 / 地图生效；Planisphere 按地图节点类型在进房间时回血（需要地图信息，且发生在内核起始快照之前）；LordsParasol 只在商店；WingedBoots 是地图移动记录。
- 只在多人下有意义的：CoveredPower（Intercept 卡）、TankPower（Tank 卡）、MultiplayerScalingModel。附带记录一个多人差异：Rust 的 CoveredPower 不会给施加者加 InterceptPower，单人模式碰不到。
- 死代码：SwordSagePower 的 `AfterCardOwnerChanged`（槽从不派发）。
- `ShouldDisappearFromDoom`（9 个怪物）：原版只在 `DoomPower.PlayVfx` 里决定死亡动画，Rust 的对应函数没有调用方。

## 待并入已知问题

格式照 `docs/KNOWN-ISSUES.md`。那份文件的标题写的是「写死数值与原版不一致」，这一条是钩子时机缺失，合并时可能要调整文件标题或另开一节；「Rust 值」「原版值」两个字段这里写的是行为。

```markdown
### GhostSeed（遗物）

- **Rust 位置**：`sts2-content/src/relics/batch_a_m.rs:2471`，`RelicId::GhostSeed` 臂只处理 `HookSlot::AfterRoomEntered`；掩码（生成表）含 `AfterCardEnteredCombat`，但没有对应处理代码
- **Rust 值**：只在开战时给手牌、抽牌堆、弃牌堆、消耗堆、打出区里的基础打击 / 防御加虚无；战斗中途进入战斗的牌不处理
- **原版值**：`GhostSeed.AfterRoomEntered` 处理开战时的全部牌，另外 `GhostSeed.AfterCardEnteredCombat` 让战斗中途进入战斗、本地关键词里没有虚无的基础打击 / 防御获得虚无
- **影响判断**：大概率无影响。复制牌会带上原牌的虚无（`CardModel.DeepCloneFields` 复制本地关键词），v0.114.0 里也没找到在战斗中新生成基础打击 / 防御的效果；只有先去掉某张打击 / 防御的虚无、再让它的复制品进入战斗这类组合才会出现差别
- **来源**：`tools/audit_hooks.py` 钩子覆盖对照，2026-11-30 人工复核；见 `docs/HOOKS-AUDIT-2026-11-30.md`
```

中文名：本机没有原版本地化文本可查，GhostSeed 的官方中文名没有核实，合并时请补上。

## 方法

- **游戏侧**：每个实体取同名类文件，加上同命名空间内的基类链（如 `Temporary*Power`、`DecimillipedeSegment`、`FlailKnight`；领域另加 `Dread` 命名空间里的 `DominionModel`，按上文折算）。在这些源码里找 `override` 方法名属于钩子集合的，加上上文的 3 个伪钩子。只看有没有重写，不看重写体做了什么；做了什么在人工复核时逐条读。
- **Rust 掩码**：解析 `generated_ids.rs` 各元数据表（按枚举顺序对行），再按上文规则叠加内容包的手写掩码和追加位；内容包里出现脚本没建模的 `hook_mask =` 赋值会打印 `WARNING`（本次没有）。
- **Rust 处理代码**：扫描 `sts2-content/src` 全部文件（去掉注释与字符串，`type HookSlotAlias = HookSlot` 这类别名先替换）。归属规则：
  - 行所在的 `XId::A | XId::B =>` 匹配臂（支持跨行多模式、`(MonsterId::X, HookSlot::Y) =>` 元组、单独一行 `(` 开头的元组），同一函数内取最外层的实体臂，内层出现的别的实体臂不改写归属；
  - 臂内对槽位的测试：`slot == HookSlot::X`、`HookSlot::X =>` 臂、`matches!(slot, ...)`；`.with(HookSlot::X)`、`.contains(...)`、`as usize`、作为函数实参传递的不算；
  - 先按槽分发、再按实体区分的写法：`HookSlot::X if p.id == PowerId::Y =>` 的守卫把该臂收窄到 Y；槽臂里 `p.id == ...` / `matches!(p.id, ...)` 比较的实体；槽臂里调用的辅助函数（深度 2）里出现的实体臂，例如 `on_after_applied`、`on_after_removed`、`temporary_power_spec`；
  - 实体臂里调用的辅助函数（深度 3、引用槽位不超过 8 个）里的槽位测试，以及以槽名结尾的辅助函数；各类的顶层分发函数和内核快速路径不当辅助函数；
  - 所在文件的类别里，函数名以实体蛇形名开头、后接槽名的（如 `cruelty_modify_vulnerable_multiplier`）。
- **复核**：被标出的条目，读游戏方法体和 Rust 侧相关位置。脚本输出里带每个 A / C 条目在内容包和内核里全部引用该实体 ID 的位置，复核时逐个看过，用来找内核通用代码里的特判（HistoryCourse、MinionPower 就是这样找到的）。

## 局限

- 只比「有没有」，不比「对不对」：三方一致只说明双方都在这个钩子上有代码，不说明 Rust 的效果、条件和顺序与原版一致。一致的 487 个实体只抽查了 10 对位置。
- 同一个钩子上多个监听者之间的先后顺序没有核对。原版按 `IterateHookListeners` 的固定顺序，Rust 按监听者收集顺序；顺序敏感的组合不在本次范围。
- 归属是启发式：一个实体臂调用了处理多个实体的辅助函数时，脚本可能把辅助函数里别的实体的槽算到它头上，造成假的「一致」或假的 D 类。开发过程中出现的这类误报都已修正，但没有办法证明一个不剩。
- 原版通过非钩子虚方法实现的行为（卡牌 `OnPlay`、`OnTurnEndInHand`、`GetResultLocationForCardPlay`，附魔 `EnchantBlockAdditive` 等，充能球的被动 / 激发，怪物招式状态机）不在比较范围；只有它们和 Rust 钩子槽对上时才会以 D 类出现。
- 自定义模式修饰符、成就、徽章没有比较。
- 全部是静态读源码，没有实际运行游戏或内核做对拍。
