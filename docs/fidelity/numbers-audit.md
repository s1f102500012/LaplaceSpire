# 写死数值对照审计（2026-11-30）

对象：`sts2-content` 里硬编码的卡牌、怪物、药水、遗物、能力数值，对照本机 v0.114.0 `sts2.dll` 反编译源码（`.local/decompiled/`）。只查、只记录，内核未改。确认的不一致记在 [`known-issues.md`](../known-issues.md)。

## 复现

```bash
python3 tools/check_card_numbers.py .local/decompiled .   # 卡牌升级数对 + 基础费用
python3 tools/audit_numbers.py .local/decompiled .        # 其余全部；--category cards|monsters|potions|relics|powers，--verbose 列出每条
```

- `tools/audit_numbers.py` 每类写一份明细到 `target/numbers-audit/<类别>.json`。
- 人工结论在 `tools/numbers_audit_reviewed.tsv`（类别、实体、数值或字段、结论、依据），脚本按这张表给每条标记打上结论，没登记的显示 `unreviewed`。以后改了内核或换了游戏版本，重跑后只需看新冒出来的 `unreviewed`。
- 结论四种：`真实不一致`、`等价写法`、`脚本误报`、`无法判断`。

## 总表

「自动一致」指脚本判为一致、没有人工逐条看过；「人工复核」指两边源码都逐条读过。

| 类别 / 检查项 | 查了多少 | 自动一致 | 被标出 | 人工复核 | 真实不一致 | 等价写法 | 脚本误报 | 无法判断 | 没复核 |
|---|---|---|---|---|---|---|---|---|---|
| 卡牌：升级数对 `if upg {A} else {B}` | 539 张 / 645 组 | 630 | 15 | 15 | 1 | 9 | 5 | 0 | 0 |
| 卡牌：基础费用 | 717 张 | 716 | 1 | 1 | 0 | 1 | 0 | 0 | 0 |
| 卡牌：元数据（类型、稀有度、目标、费用、星耗、最大升级次数、基础关键词） | 717 张 × 7 项 | 717 张中 716 张全对 | 2 项 | 2 | 0 | 2 | 0 | 0 | 0 |
| 卡牌：其余字面量（Rust → 游戏） | 128 张 / 153 个值 | 147 | 6 | 6 | 0 | 2 | 4 | 0 | 0 |
| 卡牌：游戏声明值（游戏 → Rust） | 688 个值 | 683 | 5 + 5 张没有数字 | 10 | 0 | 10 | 0 | 0 | 0 |
| 怪物：进阶三元组（级别, 进阶值, 普通值） | 112 种 / 382 组 | 382 | 1 组归属不到实体 + 1 组游戏侧独有 | 2 | 0 | 1 | 1 | 0 | 0 |
| 怪物：初始生命（普通 / 进阶，不含恐惧模式加成） | 111 种 | 111 | 1 种游戏侧解析不了 | 1 | 0 | 1 | 0 | 0 | 0 |
| 怪物：其余字面量（Rust → 游戏） | 94 种 / 190 个值 | 185 | 5 | 5 | 0 | 5 | 0 | 0 | 0 |
| 怪物：游戏常量与属性（游戏 → Rust） | 115 个值 | 110 | 5 | 5 | 0 | 1 | 4 | 0 | 0 |
| 药水：字面量（Rust → 游戏） | 48 种 / 50 个值 | 50（含 1 个百分比形式，已人工看过） | 0 | 0 | 0 | 0 | 0 | 0 | 0 |
| 药水：游戏声明值（游戏 → Rust） | 45 个值 | 43（含 1 个百分比形式） | 2 | 2 | 0 | 2 | 0 | 0 | 0 |
| 遗物：字面量（Rust → 游戏） | 137 种 / 159 个值 | 155（含 2 个百分比形式） | 4 | 4 + 抽查 30 种 | 0 | 2 | 2 | 0 | 0 |
| 遗物：游戏声明值（游戏 → Rust） | 146 个值 | 140（含 2 个百分比形式） | 6 + 57 种没有数字 | 63 | 0 | 63 | 0 | 0 | 0 |
| 能力：字面量（Rust → 游戏） | 42 种 / 47 个值 | 40（含 3 个百分比形式） | 7 | 7 + 抽查 30 种 | 0 | 6 | 1 | 0 | 0 |
| 能力：游戏声明值（游戏 → Rust） | 23 个值 | 22（含 3 个百分比形式） | 1 + 1 种没有数字 | 2 | 0 | 2 | 0 | 0 | 0 |

被标出的条目全部人工复核过，没有剩下的。药水和怪物被标出的很少，所以没有额外抽查；遗物、能力各从脚本判为一致的实体里按固定种子随机抽了 30 种，逐个对照数值的用途，没有发现新问题。「百分比形式」是脚本自动接受的写法（Rust `Dec::HALF` 对游戏 `DynamicVar("HealPercent", 50m)`），这 6 条（药水 1、遗物 2、能力 3）也都人工看过：Ambergris、LizardTail、MeatOnTheBone、FlutterPower、SoarPower、ShrinkPower。

合计 `真实不一致` 1 条：追命之刃 SeekingEdge。

## 各项说明

### 卡牌

**升级数对**（`check_card_numbers.py`）：游戏侧 = `CanonicalVars` 基础值 + `OnUpgrade` 增量，Rust 侧 = 每个 `CardId::X =>` 臂里的 `if upg { A } else { B }`。15 组没解释上的逐条结论：

| 卡牌 | Rust | 结论 | 依据 |
|---|---|---|---|
| SeekingEdge 追命之刃 | 1→5 | 真实不一致 | 见 KNOWN-ISSUES |
| Cascade、Tempest、MultiCast、Malaise | X+0 → X+1 | 脚本误报 | 游戏 `OnPlay` 里 `ResolveEnergyXValue()` 后 `if (IsUpgraded) num++`，脚本只读 `CanonicalVars` |
| Darkness | 1→2 | 脚本误报 | 游戏 `OnPlay` 字面量 `IsUpgraded ? 2 : 1` |
| Jackpot、PrimalForce、Splash、Stoke、TheLovers、TheMoon | 0→1 | 等价写法 | Rust 的数是「生成牌的升级等级」，游戏是 `if (IsUpgraded) CardCmd.Upgrade(...)`，升级改行为不改数 |
| Friendship、SharedFate | 负数对 | 等价写法 | 游戏把力量减少量存成正数、施加时取负 |
| HeavyShot | 2→3 | 等价写法 | 游戏 `AimMultiplier` 3→4，经 `AimPower.ModifyDamageAdditive` 调 `HeavyShot.ModifyAimAmount` 把瞄准乘倍；Rust 里瞄准本身由 AimPower 加一份，HeavyShot 臂再加 `aim × (倍率−1)` |

**基础费用**：唯一差异 Cascade（Rust 0，构造函数 -1）为等价写法。`CardEnergyCost` 构造时 `Canonical = CostsX ? 0 : canonicalCost`，Cascade 有 `HasEnergyCostX => true`，所以游戏里的有效基础费用也是 0；同为 X 费的其余 11 张牌构造函数本来就写 0。

**元数据**：`CARD_META_TABLE` 逐行对构造函数 `base(费用, 类型, 稀有度, 目标)`、`MaxUpgradeLevel`、`CanonicalStarCost`、`CanonicalKeywords`；X 费按上一条折算成 0。717 张里只有 MadScience 的类型（Rust `None`，构造函数 Attack）和目标（Rust Self，构造函数 AnyEnemy）不同，属等价写法：游戏用 `Type` / `TargetType` 属性按运行时选的形态返回，构造函数里的只是占位。

**其余字面量**：去掉升级数对后，Rust 臂里剩下的数字是否在游戏类（含同命名空间的基类，另加「基础值 + 升级增量」）里出现。6 条：MadScience 4/5/7/9 是私有字段里形态枚举的序号（误报）；DingyDagger 2 是游戏 `UpgradeValueBy(3 + CurrentUpgradeLevel)` 的闭式（等价，`UpgradeInternal` 先自增等级再调 `OnUpgrade`）；TheShot 3 是 Rust `on_upgrade` 给私有字段 `TheShot._extraDamage` 加 3，0.114.0 的 TheShot 没有这个字段，Rust 也没有地方读它，是不起作用的死代码（等价）。

**游戏声明值**：反向检查，游戏 `CanonicalVars` 里的每个值是否出现在 Rust 对应实体的数字里。5 条都是卡面变量照抄能力里的阈值、实际逻辑在能力类里（Cacophony 33、DanseMacabre 2、PaleBlueDot 5）或只用于显示（ShadowStep 3），以及 DeathsDoor 的 `1 + RepeatVar(2)` 被 Rust 写成 3。另有 5 张牌 Rust 臂里没有数字：Amnesia（数值在 `dread_blitz.rs` 与 AmnesiaPower 里）、BladeSymphony（多人专用，Rust 不实现，单人内核里不会出现）、GeneticAlgorithm（数值在 `read_ga_*` 辅助函数里，1 / 3 / 升级 +1 都对）、SpoilsMap（金币，战斗外）、Tank（1.5 / 0.5 在 TankPower / GuardedPower 里）。

### 怪物

- 参数顺序已分别确认：游戏 `AscensionHelper.GetValueIfAscension(level, ascensionValue, fallbackValue)`；Rust `BattleState::ascension_value(level, asc_val, fallback)`、`act1.rs` 的 `asc` / `dec_asc`、`act3_shared.rs` 的 `asc_val` 和闭包 `tough(high, low)` / `deadly(high, low)` 都是「进阶值在前」。脚本按文件解析闭包绑定的级别，多行调用会拼接后再匹配。
- 382 组三元组全部与同名游戏类（含基类，如 MysteriousKnight : FlailKnight、DecimillipedeSegment* : DecimillipedeSegment）一致，没有级别错位或前后对调。
- 1 组归属不到实体：`act3_shared.rs:619` Axebot 重生生命 `asc_val(ToughEnemies, 80, 70) + (2 - stock) * 10`，与游戏 `MinInitialHp = GetValueIfAscension(ToughEnemies, 80, 70) + RespawnMaxHpBonus`（`RespawnCount * 10`，`RespawnCount = 2 - StockAmount`）相同，等价。Axebot 的初始生命也因此在游戏侧解析不了，同一条结论。
- 游戏侧有、Rust 侧没以三元组出现的：TrackerRubyRaider `(DeadlyEnemies, 1, 1)`，两档都是 1，误报。另有 14 组两档同值的三元组 Rust 写成了普通字面量，脚本已自动核到。
- 初始生命：Rust `monster_initial_hp_range` 的每个臂分别按普通、进阶代入求值，对游戏 `MinInitialHp` / `MaxInitialHp`，111 种一致。恐惧模式的生命加成（CeremonialBeast、LagavulinMatriarch、TheInsatiable 等的 `IsDread() ? N : 0`）两边都按非恐惧模式取 0，没有核对 N。
- 其余字面量 5 条：DecimillipedeSegment 去重循环的 16 步上限（游戏无上限，三节最多不会走到 16 步，等价）；ThievingHopper 偷牌优先级 2/3（对应游戏按顺序排列的判定列表下标，等价）。
- 游戏常量 5 条：Noisebot `_noiseStatusCount = 2` 未被引用、招式里两次各生成 1 张 Dazed，Rust 同（等价）；TestSubject `_baseTestSubjectNum`、WaterfallGiant `_maxPressureBuildup` 未被引用，WaterfallGiant 另两个是音乐参数（误报）。

### 药水

67 种全部在脚本范围内（游戏多出的 DeprecatedPotion 不在 Rust 枚举里）。Rust → 游戏没有标出；反向 2 条：BeetleJuice 的 30 是 ShrinkPower 的减伤百分比（Rust ShrinkPower 用 0.7 倍），施加层数 4 与 `RepeatVar(4)` 一致；FoulPotion 的 `GoldVar(100)` 只在商店房间生效，内核只模拟战斗。

### 遗物

- Rust → 游戏 4 条：BrilliantScarf 5（游戏 `CardsVar(6)`，第 6 张牌触发即「已打出 5 张」）、ToyBox 15（`Combats 3 × Relics 5`）为等价；FurCoat 2（坐标两两成对）、RainbowRing 4（Rust 移植的私有字段个数）为误报。
- 反向 6 条全部等价：BigMushroom 20、FurCoat 8 只在战斗外用；RedSkull 50%（游戏 `CurrentHp > MaxHp × 50 / 100`，Rust `current_hp * 2 > max_hp`）；TheBoot 的 `DamageThreshold 4` 只用于显示；BrilliantScarf 6、ToyBox 5 同上。
- 57 种遗物有游戏声明值但 Rust 臂里没有任何非平凡数字：逐个查了游戏类覆盖的钩子，55 种只有 `AfterObtained`、奖励、商店、休息处、地图这类战斗外钩子；BiiigHug（战斗内只在洗牌时加 1 张 Soot）和 PumpkinCandle（战斗内只加 1 点能量）的战斗内数值是 1，Rust 有实现。

### 能力

- Rust → 游戏 7 条：ExplosivePower 3/4/5/7 与 SlipperyPower 2 的数值在恐惧模式的 `WaterfallGiantDominion.GetExplosiveAmount`、`VantomDominion.AfterRoomEntered` 里，不在能力类里，两边一致；ShowOffPower 5 是 ShowOff 卡的 `_baseAim = 5`；RollingBoulderPower 999999999 是数值上限，误报。
- 反向：TankPower `DamageDecrease 0.5` 只用于显示，实际减伤在 GuardedPower，Rust 的 GuardedPower 用 0.5。WitheringPresencePower Rust 里没有数字：游戏按自己的 `CardsLeft 6` 倒数、到 0 重置为 6，Rust 拿能力层数当阈值，而 Aeonglass 施加的层数就是 6（`act3_shared.rs`），单人下每个目标一个实例，结果相同。

## 方法

- **归属**：Rust 一行数字归给包住它的 `Enum::Name =>` 匹配臂，支持 `A | B =>` 多模式、跨行模式、`(MonsterId::X, "MOVE") =>` 元组模式和单独一行 `(` 开头的多行元组；臂按缩进结束，结束后回到外层函数的归属。函数名里含实体的蛇形名（如 `reconcile_red_skull`、`fur_coat_is_marked_current_point`，能力名可去掉 `Power` 后缀）时，整个函数归给该实体。作为参数传的 `PowerId::X,` 这类假臂头不会改写当前归属。`CardId::X => Some(12)` 形式的本地下标表整行跳过。
- **数字**：去掉注释与字符串；`[T; N]`、`with_capacity(N)`、移位量不算；`Dec::from_parts(m, s)` 折成 m/10^s，`Dec::TWO` / `HALF` / `THREE_QUARTERS` / `SEVENTY_PERCENT` / `ONE_POINT_FIVE` 折成数值；按绝对值比较；0 与 1 视为平凡值不比。
- **范围**：各类别自己的目录，加上 `lib.rs`、`orbs_enchantments_afflictions.rs`、`dread_blitz.rs`（热路径与恐惧/闪击模式代码）；怪物只看 `monsters/`。
- **游戏侧**：同名类文件加上同命名空间内的基类链。

## 局限

- 字面量检查是集合比较：Rust 写错的数如果恰好在游戏类别处出现过（例如把 3 写成同类里另一个变量的 2），检查不出来。反向检查和抽查能补一部分，不能补全。
- 归属不到实体的数字没有检查：卡牌 136、药水 115、遗物 108、能力 122 个值，大多在 `lib.rs` 的通用热路径和下标表里。
- 能力的作用量大多取自 `p.amount`，本身不写死；施加多少层归在施加方（卡牌、怪物、药水、遗物）里查。
- 数值分散在别的类里的情况（恐惧模式 Dominion、卡牌常量、`CardModel` 基类常量）只能靠被标出后人工追。
- 只比数值，不比行为：触发时机、目标选择、招式状态机的顺序与权重、关键词的升级变化、X 费以外的特殊费用规则都没查。
- 恐惧 / 闪击模式只覆盖到上面提到的几处；初始生命里的恐惧模式加成没有核对。
- 战斗外效果（金币、最大生命、奖励、商店）不在内核范围，相关游戏值按「战斗外」处理。
- 全部是静态读源码，没有实际运行游戏或内核做对拍。
