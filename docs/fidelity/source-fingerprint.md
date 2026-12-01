# 原版源码指纹（2026-11-30）

问题：游戏还在抢先体验期，更新频繁，内核规则是照 v0.114.0 源码手写移植的。每次更新后，要靠人把原版改动过的实体找出来重新对一遍。本工具给每个实体记下它在原版源码里对应逻辑的指纹，新版本出来后重新算、两份比对，自动列出「原版逻辑变了、需要人去同步」的实体，并指出变在哪个子块。工具与用法见 [`tools/source-fingerprint/README.md`](../../tools/source-fingerprint/README.md)。本文只写实测；推断处标「推断」。

指纹只比较原版的两个版本，**不能发现移植错误**（内核和原版本来就不一致的地方，见 `docs/known-issues.md`、钩子与数值审计）。

## 做法

1. **提取**（`extractor/`，C#）：SDK 自带的 Roslyn 做纯语法分析（不建语义模型），每个顶层类型输出一行 JSON，成员（方法、构造函数、属性、字段、事件、索引器、嵌套类型）各带一棵规范化语法树。树是通用的「节点种类 + 子节点 + 有意义的记号」，不按语法种类挑着导出，所以没有转译小样那种 `raw` 盲区。
2. **规范化与哈希**（`fp.py`，Python）：剔除表现语句与表现成员 → 局部变量改名 → 序列化 → SHA-256 取前 16 位十六进制。
3. **分块**：每个成员一个块，块名 = 类别 + 签名（如 `hook:OnPlay(PlayerChoiceContext,CardPlay)`）；实体另有按类别汇总的子指纹、钩子集合指纹 `hookset`、本类总指纹 `own`，以及把非框架基类链也算进去的总指纹 `total`。
4. **比对**（`diff`）：先比 `total`，变了再逐块比，报出变化的块、基类变化、引擎层变化。

### 进指纹的

- **构造函数的 `base(...)` 实参**（牌的费用、类型、稀有度、目标）与构造函数体 → `meta:.ctor`。
- **重写属性**：值是字面量、枚举、集合或 `AscensionHelper.GetValueIfAscension(...)` 的记 `meta:`（`Rarity`、`Type`、`StackType`、`CanonicalKeywords`、`MaxInitialHp`、`TargetType`、`Usage`……）；带逻辑的记 `logic:`。
- **数值声明** → `vars:`：`CanonicalVars`，以及值是简单常量的非重写属性（怪物的 `SwingDamage` 一类）。
- **升级规则** → `upgrade:OnUpgrade()`。
- **钩子**：每个重写方法一块 `hook:`（含 `OnPlay`、`OnUse`、怪物的 `GenerateMoveStateMachine`）；重写方法名的集合另记 `hookset`。
- **本类辅助成员**：非重写的方法与属性 → `helper:`（怪物招式方法、遗物计数属性等）；字段 → `field:`（含常量值）；嵌套类型 → `nested:`。快照里记下每块引用了本类哪些成员，辅助成员变了时报告列出调用它的成员。
- 树里保留：数值常量（按「类型:规范值」，`8.0m` 与 `8m` 相同）、调用的游戏接口与参数（含 `silent: true` 这类命名实参）、控制流结构、运算符、类型实参（`PowerCmd.Apply<VulnerablePower>`）、修饰符。
- **字符串字面量**参与指纹但只存哈希：怪物招式 ID（`"SWING_1"`）、`DynamicVars["OrbCount"]` 的键这类是行为的一部分。提取器输出里就没有字符串原文。

### 被忽略的

| 内容 | 怎么忽略 | 依据 |
|---|---|---|
| 空白、注释、`#region`/`#if`、XML 文档、特性 `[...]` | 提取时丢掉全部 trivia 与 AttributeList | 不影响行为 |
| 括号、`global::`、`this.`/`base.` 限定 | 不进树（`base.X` 调用与当前成员同名时保留，那是调基类实现） | 反编译器的书写选择 |
| 局部变量、参数、lambda 参数、模式变量的名字 | 按首次声明顺序改名为 `v0`、`v1`…（在剔除表现语句之后改，加删一个表现局部不影响编号） | 反编译器给的局部名不稳定 |
| 局部声明的类型（`Creature x` 与 `var x`） | 统一记 `var` | 反编译器在两者间的选择不稳定；类型由初值决定 |
| 编译器生成的只读集合包装 `<>z__ReadOnlyArray` 等、集合表达式、带初值的数组 | 统一成 `Coll` | 同一语义的不同写法，随反编译器语言版本设置变化 |
| 嵌入语句有无花括号、表达式体与块体 | 统一成块体 | 书写差异 |
| 成员顺序 | 块按名字排序 | 不影响行为 |
| 表现语句（语句级） | 见下 | 只动场景树、动画、音效、特效 |
| 表现成员（成员级） | 整个成员不进行为指纹，另算一个 `presentation` 哈希，变化时报告归入「仅表现成员变化」 | 只给界面用 |
| 本地化文本 | 不在 DLL 里；DLL 里只有本地化键（字符串，已哈希），本地化键所在的 `Title`/`Description` 等成员属表现成员 | — |

**表现语句**沿用转译小样 `tools/transpile-pilot/py/lift.py` 的忽略表（`fp.py` 直接导入，不复制）：

1. 接收者或类型名是 Godot 节点类（`N` + 大写 + 小写开头：`NCombatRoom`、`NCreature`、`N*Vfx`），在 `MegaCrit.Sts2.Core.Nodes.*`，只操作场景树；
2. 命令类里只做动画、音效、特效、等待、预览的（`VfxCmd.*`、`SfxCmd.*`、`Cmd.Wait`、`CreatureCmd.TriggerAnim`、`CardCmd.Preview`、`MelodyCmd.PlayMelodyVfx`、`PowerCmd.FlashIfNeeded`）以及 `TaskHelper`、`Log`、`NAudioManager` 等；
3. 攻击构造器上只设表现参数的链节（`WithHitFx`、`WithAttackerAnim`……）从调用链里摘掉，链的其余部分保留；
4. 角色类的动画名/延时查询、`Flash()`、`GetCreatureNode` 等方法名。

两处例外（与转译小样不同）：**`Mathf`** 不算表现——实体里用它做 `Clamp`/`Min`/`Max`/`FloorToInt`（读码见到 10 处）；**`SaveManager`** 不算表现——实体读存档进度与偏好（快速模式、试验体击杀数），保守起见进指纹。

在此之上补了三条：声明类型是 Godot 类型（`NCreature`、`Vector2`、`Color`、`Tween`……，提取器给声明打 `x:godot` 标记）或初值本身是表现调用的局部变量记为「表现局部」，删掉声明以及以它为接收者的调用/赋值语句；`if`/循环/`using` 删空了就整句删（典型是 `if (TestMode.IsOff) { 特效 }`）；语句里带 lambda 且 lambda 里有非表现调用时不删（实例：`RollingBoulderPower` 把伤害回调挂在特效节点的信号上）。v0.114.0 的实体里删掉 1561 条表现语句（按删除时所在层计；快照统计里的 `presentation_statements_removed` = 2982 另含引擎层、被删 `if`/循环内部的语句与摘掉的攻击构造器链节）。抽查了删除最多的几类（`TriggerAnim` 400、`Flash` 275、`?.` 访问场景节点 182、`SfxCmd.Play` 133、Godot 局部 126、`Cmd.Wait` 91、删空的 `if` 86 等）的样本，没看到误删逻辑；第一版曾因「初值里含表现调用就删局部」误删了 `BlossomShot` 的层数局部，以及 8 张射击牌与 `PerfectedStrike` 的 `attackCommand`（连带删掉了真正出伤害的语句），已改为只看初值的最外层调用，并在全量上复核：以被删局部为接收者而被删的语句只剩场景节点、补间动画、商店房间节点上的调用。

**表现成员**：名字是 `ExtraHoverTips`、`Title`、`Description`、`ShouldShowMoveInBestiary` 等，或名字里含 `HoverTip`、`LocKey`、`Sfx`、`Vfx`、`Anim`、`Visual`、`Portrait`、`Icon`、`Bestiary`、`Spine`、`Glow`、`Asset`、`Path`、`Bgm`、`Background`、`DisplayAmount`、`ShowCounter` 等，或类型/参数里有 `LocString`、`IHoverTip`、`DamageSfxType`、Godot 类型。v0.114.0 共 1640 个成员被归为表现成员。名字规则有误伤：`Osty.CheckMissingWithAnim` 名字带 `Anim`，实际返回 `owner.IsOstyMissing`、牌的出牌逻辑依赖它，已放进显式保留表 `KEEP_MEMBERS`。

### 基类与引擎层

- **非框架基类**：实体命名空间里被别的实体继承的类与抽象类（v0.114.0 有 7 个：`TemporaryStrengthPower`、`TemporaryDexterityPower`、`TemporaryFocusPower`、`TemporaryThornsPower`、`DecimillipedeSegment`、`FlailKnight`、`BattlewornDummyEventEncounter`），沿直接基类链走到框架类为止，链上各类的 `own` 指纹并进实体的 `total`。29 个实体有这种依赖。基类变了，`diff` 在每个子类下报「基类 X changed」及基类里变化的块，另汇总「基类 → 受影响实体数」。
- **引擎层**：实体共用的代码单独做一组指纹，按「类 → 成员」各一块，范围是 `MegaCrit.Sts2.Core.` 下的 `Models`（框架基类 `CardModel`、`PowerModel`……）、`Models.Characters`、三种池、`Models.Modifiers`、`Commands`、`Commands.Builders`、`Hooks`、`Combat`（含 History）、`CardSelection`、`GameActions`、`Entities.{Cards,Creatures,Players,Powers,Orbs,Potions,Relics,Intents,Enchantments,Ascension,Rngs}`、`MonsterMoves.*`、`ValueProps`、`Localization.DynamicVars`、`Helpers`、`Random`、`Context`、`Extensions`、`Factories`（列表在 `fp.py` 的 `ENGINE`）。纯表现的类（`VfxCmd`、`SfxCmd`、`Cmd`、Godot 节点类）不收。v0.114.0：357 个类、5752 个成员。
- **引擎层的影响面**（估计，按名字匹配）：框架基类变了 → 该类别全部实体；否则数「直接调用了变化的 `类.成员`」（含 `X.Instance.Y` 单例访问）或「重写的钩子名以变化成员名结尾」（`Hook.ModifyStarCost` → 重写 `TryModifyStarCost` 的实体）的实体。快照里每个实体记了它引用的引擎类与 `类.成员`（只有名字）。
- **跨实体引用**：实体引用的其它实体名（如 `Bash` 用到 `VulnerablePower`）也记下，某实体行为变了，引用它、自身没变的实体列入「间接受影响」。

### 反编译输出的稳定性

- **同一份反编译源码跑两次**：两份快照逐字相同（`cmp`）；换 `PYTHONHASHSEED` 再跑一次也相同。快照里全部集合都排序后输出，不依赖哈希顺序。
- **重新反编译同一个 DLL**：本机 Steam 目录的 `sts2.dll`（`release_info.json` 记 v0.114.0、提交 `a7b9a9c0`，与反编译目录 `AssemblyInformationalVersion` 的提交号一致）用 `ilspycmd 9.1.0.7988 -p` 重新反编译（12 秒、峰值内存 1.1 GB）：3898 个 `.cs` 文件与原反编译目录逐字节相同（只有 `sts2.csproj` 里的相对路径不同），快照逐字相同。即同一反编译器、同一设置下输出是确定的。
- **换反编译设置**（用来估计规范化抵消了多少差异）：
  - `-lv CSharp11_0`（原为 12.0）：10 个文件文本不同；实体 0 个报警，引擎层 1 个成员报警（`StringHelper.Unslugify`，文本处理，与战斗无关）。差异主要是集合表达式，被 `Coll` 规范化吸收。
  - `-lv CSharp7_3`：3893 个文件文本不同，28 处解析错误；1665 个实体里 477 个报警（多数是 `hook`/`hookset`，推断主要来自签名里的可空注解与语法改写），引擎层 132 个类报警。所以**新旧快照必须用同一版本、同一设置的反编译器**；快照记下 `decompiler`（手填）与 `decompiled_lang_version`（取自反编译出的 `.csproj`），两份不同时 `diff` 警告。
- 为抵消反编译器不确定性做的规范化：局部改名、局部声明类型统一 `var`、`this.`/`base.` 限定与括号去掉、集合包装统一、块体统一、成员排序、数值字面量规范化。这些只在跨版本/跨设置时起作用；同版本同设置下原始文本本来就逐字节相同。

## 验证

自测脚本 `tools/source-fingerprint/selftest.py`：从反编译目录拷 10 个类文件（`Bash`、`BouncingFlask`、`Offering`、`NoxiousFumesPower`、`TemporaryStrengthPower`、`FlexPotionPower`、`PenNib`、`FlexPotion`、`AxeRubyRaider`、`PowerCmd`）到 `target/` 下，每个用例改一处、重新 `snapshot`、与基线 `diff`。共 43 项，**全部通过**，约 10 秒。

- **稳定性** 1 项：同一副本两次快照逐字相同。
- **不该报警** 17 项，误报 0：改局部变量名（2 项）、改参数名、显式类型改 `var`、加注释与空行（行注释、块注释、文档注释）、调整成员顺序（牌、怪物）、改动画调用参数、改命中音效、改受击音效类型、改提示框、改描述本地化键（基类能力）、改等待时长、遗物钩子里加特效与 `Flash()`、改特效颜色与等待、`base.`/`this.` 限定与多余括号、表达式体改块体。其中改受击音效类型、改提示框两项只引起表现成员哈希变化，报告归入「仅表现成员变化」，不进同步清单。
- **应该报警** 25 项，漏报 0，子块全部指对：

| 改动 | 报在 |
|---|---|
| 牌：伤害 8→9、费用 2→1、目标 AnyEnemy→AllEnemies、升级增量 2→3、关键词 Exhaust→Retain | `vars:CanonicalVars`、`meta:.ctor()`（费用、目标两项）、`upgrade:OnUpgrade()`、`meta:CanonicalKeywords` |
| 牌：删一条 `PowerCmd.Apply`、条件 `== null` 取反 | `hook:OnPlay(...)` |
| 牌：多重写一个钩子 | `hook:AfterTurnEnd(...)` 新增 + `hookset` |
| 能力：叠加方式、增减益类型 | `meta:StackType`、`meta:Type` |
| 能力：条件取反、施加层数 `Amount`→`Amount + 1` | `hook:AfterSideTurnStart(...)` |
| 基类 `TemporaryStrengthPower`：钩子里符号取反、`StackType` 改变 | 子类 `FlexPotionPower` 报「基类 changed」+ 基类的 `hook:AfterSideTurnEnd(...)` / `meta:StackType`；引用它的 `FlexPotion` 列入间接受影响 |
| 遗物：触发阈值 9→4、计数取模 10→5、删一个钩子 | `hook:ModifyDamageMultiplicative(...)`、`helper:AttacksPlayed`、`hook:AfterCardPlayed(...)` 删除 + `hookset` |
| 药水：目标类型、数值 5→6 | `meta:TargetType`、`vars:CanonicalVars` |
| 怪物：血量 21→25、伤害 13→14、招式后继、删招式里的格挡、改招式 ID 字符串 | `meta:MinInitialHp`、`vars:BigSwingDamage`、`hook:GenerateMoveStateMachine()`、`helper:SwingMove(...)`（报告附「调用它的成员：hook:GenerateMoveStateMachine()」）、`hook:GenerateMoveStateMachine()` |
| 引擎：`PowerCmd.Apply` 的条件 `== 0m`→`< 0m` | 引擎层 `Commands.PowerCmd` 的 `helper:Apply(PlayerChoiceContext,PowerModel,...)` |

- **引擎层影响面**：没有真实的引擎改动可比，用在全量快照上直接改哈希的方式核对估计值（不是源码改动，只验证计数逻辑）：`PowerCmd.Apply` → 511 个实体，`CardModel` 任一成员 → 718 张牌，`CreatureCmd.Damage` → 78 个，`Hook.ModifyStarCost` → 2 个（`VoidFormPower`、`BrilliantScarf`，正是 KNOWN-ISSUES 里星费钩子一条涉及的两个），`Hook.AfterCardPlayed` → 75 个；`CombatManager.IsEnding`、`CardPile.AddInternal` → 0 个（实体不直接调用它们，见「局限」）。

## 回顾性检验：已修复的移植错误若以原版变更的形式出现

`docs/known-issues.md`「已修复」共 22 条。逐条假设「原版在某次更新里发生了与该错误同类型的变化」，按上面敏感性实验的结果判断能否报出、报在哪：

| 条目 | 同类原版变化 | 能否报出、报在哪 |
|---|---|---|
| 射击牌入堆补箭位（`CardPile.AddInternal`） | 引擎牌堆逻辑变 | 能，引擎层 `Entities.Cards.CardPile`；影响面估计为 0（实体不直接调用），排序靠后 |
| 护臂 Vambrace | `TriggeringCard == null` 时的倍率变 | 原版逻辑变化能，`hook:ModifyBlockMultiplicative`（同 S15）；这条错误本身出在内核导入层，与原版无关 |
| 压缩 Compact | 改用批量/逐张 `CardCmd.Transform`；批量版的下标规则变 | 前者能，`hook:OnPlay`（同 S05）；后者能，引擎层 `Commands.CardCmd` |
| 星费钩子 `ModifyStarCost` | `Hook.ModifyStarCost` 里的提前返回条件变 | 能，引擎层 `Hooks.Hook`，影响面 2 个实体（实测计数） |
| 自伤牌的伤害来源 | 牌改调另一个 `CreatureCmd.Damage` 重载/实参；重载内部取来源的方式变 | 前者能，`hook:`（调用与实参在树里）；后者能，引擎层 `Commands.CreatureCmd` |
| 伤害记录追加顺序、结算后钩子顺序、宠物 blockRedirect（3 条） | `DamageResults.AllResults` / `CreatureCmd.Damage` / `GetDamageResults` 变 | 能，引擎层 `Entities.Creatures.DamageResults`、`Commands.CreatureCmd` |
| 启迪 Enlightenment | `reduceOnly: true` 等实参变 | 能，`hook:OnPlay`（命名实参与字面量都进树） |
| 追命之刃 SeekingEdge | 施加层数 1→5 | 能：写在 `OnPlay` 里的字面量报 `hook:OnPlay`（同 S12），写在 `CanonicalVars` 里报 `vars:`（同 S01） |
| 幽灵种子 GhostSeed | 多一个 `AfterCardEnteredCombat` 钩子 | 能，`hook:` 新增 + `hookset`（同 S06） |
| 虱群之母 Curled | `CurlUpPower.AfterCardPlayed` 里写 `Curled` 的语句变 | 能，能力的 `hook:AfterCardPlayed`；`LouseProgenitor.Curled` 属性变报 `helper:` |
| 命令行愚者基础箭位 | `BaseArrowSlotCount` 或 `PlayerCombatState` 构造变 | 能，引擎层 `Models.Characters.*` / `Entities.Players.PlayerCombatState`；这条错误本身在命令行建局 |
| 自动出牌遇到选择 | `CardCmd.AutoPlay` 传 choiceContext 的方式变 | 能，引擎层 `Commands.CardCmd` |
| 出牌序号编号基准 | `MelodyCmd.IsFirstPlayThisTurn` 的判断变 | 能，引擎层 `Commands.MelodyCmd`；序号基准本身是抓取器与内核的约定，原版没有对应 |
| 循环逐张自动出牌（ChoChorus 等） | 牌的循环结构变 | 能，`hook:OnPlay`（控制流在树里，同 S07） |
| 卫队 Guards（内核空实现）、丰饶 Abundance（漏了选择） | `OnPlay` 变 | 能，`hook:OnPlay`；但「内核是空实现/漏选择」这种移植错误本身指纹发现不了 |
| 「阻止战斗结束」钩子（通用机制漏判） | `CombatManager.IsCombatEnding` 变；某能力的 `ShouldStopCombatFromEnding` 变 | 前者能报引擎层 `Combat.CombatManager`，但影响面估计为 0（实体经 `CardSelectCmd` 等间接依赖，引擎层内部调用链不传播），也说不出内核里 56 处调用点要改；后者能，`hook:ShouldStopCombatFromEnding` |
| 永恒牌不能被变化 | `CardModel.IsTransformable` 变 | 能，引擎层 `Models.CardModel`，影响面全部 718 张牌（框架基类） |
| 瀑布巨人将爆后不爆炸 | `TriggerAboutToBlowState`、`SteamEruptionPower.AfterDeath`、`MoveState` 的 `_performedAtLeastOnce` 变 | 能，分别报 `helper:`、`hook:`、引擎层 `MonsterMoves.MonsterMoveStateMachine.MoveState` |
| 搜索单个动作没有上限 | — | 不适用（搜索侧，原版没有对应） |

归纳：数值抄错、升级增量、费用/目标/关键词、漏钩子/多钩子、条件与控制流、实参变化这几类原版变化都能报，并能指到子块（敏感性实验逐类验证）。报不好的是：引擎层内部的间接依赖（能报出类与成员，但影响面估计偏小、需要人判断波及哪些内核调用点）；以及本来就不是原版变化的问题（内核导入层、命令行建局、抓取器约定、搜索）。「内核空实现」「内核漏判通用机制」这类移植错误本身，指纹工具发现不了，要靠钩子审计与对拍。

## 基线快照

- 位置：`tools/source-fingerprint/baselines/v0.114.0.json`（与工具放在一起，`corpus/` 留给求解语料）。约 2.2 MB、2048 行，实体、基类、引擎类各占一行，`git diff` 可以按实体看变化。
- 统计（v0.114.0）：

| 类别 | 实体数 | 内核枚举 | 只在游戏 |
|---|---|---|---|
| card | 718 | 717 | `DeprecatedCard` |
| power | 303 | 303 | — |
| relic | 317 | 315 | `DeprecatedRelic`、`VakuuCardSelector`（框架基类是 `ICardSelector`，不是遗物） |
| potion | 68 | 67 | `DeprecatedPotion` |
| monster | 122 | 112 | `Architect`、`BigDummy`、`DeprecatedMonster`、3 个 `TheAdversaryMk*`、4 个测试怪 |
| orb / enchantment / affliction / dominion | 5 / 23 / 7 / 12 | 5 / 22 / 7 / 12 | `DeprecatedEnchantment` |
| encounter | 90 | 无对应枚举 | — |

  共 1665 个实体、9034 个行为块（meta 2818、hook 2336、vars 1234、field 916、helper 806、upgrade 656、logic 225、nested 43），非框架基类 7 个，引擎层 357 个类、5752 个成员；内核枚举里的实体在快照里都有（「只在内核」为 0）。
- **能否入库**：快照只含实体名、成员签名、引擎层类名/成员签名、引用的接口名与哈希值；字符串字面量在提取器里就只剩哈希。`selftest.py --check-snapshot` 检查：33927 个叶子字符串全部符合「哈希/标识符/签名」字符集；与源码里 4096 个字符串字面量重合的 244 个全是单个标识符（`DynamicVars` 的键名、`nameof` 产生的名字恰好与类名/成员名相同，如 `Damage`、`Block`、`DexterityPower`），没有句子、路径、本地化键等原文。中间文件（`target/source-fingerprint/work/*.jsonl`，规范化树，含标识符、不含字符串原文）不入库。
- 快照里没有本机路径；`assembly_informational_version` 取自反编译目录的 `Properties/AssemblyInfo.cs`，`game_version` 与 `release_commit` 取自 `release_info.json`。

## 已知风险与局限

漏报（原版行为变了但没报）：

- **表现规则误删**：名字规则（`Anim`、`Visual` 等）可能把带逻辑的成员当表现成员（已知一例已保留）；语句级规则删掉以表现局部为接收者的语句，如果新版本在特效对象上挂逻辑（像 `RollingBoulderPower` 的信号回调那样，但不用 lambda），会漏。改了忽略规则后要跑自测。
- **引擎层不传播**：引擎层内部的调用关系没有展开，影响面只按实体直接引用的名字估计，实例方法、属性链（`Owner.Creature.Block`）不计入。引擎层的报警要人看。
- **范围之外**：只收了上面列的命名空间。`Godot` 场景/资源里的数据、本地化文本、`Mocks` 命名空间、未列入 `ENGINE` 的命名空间（如 `Rooms`、`Runs`）的变化看不到。
- **只看语法**：没有语义模型，同名重载在影响面估计里不区分；局部变量与同名字段/属性的区分靠「是否在本成员里声明过」。

误报（行为没变但报了）：

- **反编译器版本或设置不同**：实测 C# 7.3 设置下 477 个实体报警。必须用同一反编译器、同一设置。
- 表现规则没覆盖的新表现接口（不是 `N*` 节点、也不在忽略表里的新类）、逻辑成员里新加的日志或本地化键（字符串哈希会变）。
- 签名里的可空注解、成员改名（重构）会显示为删除 + 新增。

拿不准的取舍：

- `SaveManager` 算行为（进指纹），会因存档相关的改动误报；`TaskHelper` 沿用转译小样算表现：模型命名空间里的 `TaskHelper.RunSafely(...)` 绝大多数传的是播放特效/台词的方法（`DoActivateVisuals` 21 处等），例外是遗物 `LordsParasol` 的 `RunSafely(PurchaseEverything())`（商店逻辑，非战斗）——这一句被当表现删掉，被调方法本身仍作为 `helper:` 块进指纹。
- 「只在内核」「只在游戏」用的是类名对枚举名；`encounter` 进了快照但内核没有对应枚举。
- 分数（`hookset` 6、`hook`/`logic` 4、`meta`/`vars`/`upgrade`/`helper` 3、`field` 2、每个变化的基类 4、新增实体 10、删除 8）是拍定的，只用于排序。
