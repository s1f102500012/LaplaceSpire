# 恐惧模式（Dread）只读审计（2026-12-01）

背景见 [`LAPLACE-STEP1-PLAN-2026-12-01.md`](LAPLACE-STEP1-PLAN-2026-12-01.md) 第 9 节：进阶 10 跑通后主攻恐惧模式。本文只读代码，不改 Rust / C#，不编译、不跑测试、不运行宿主或游戏。

- 原版：《杀戮尖塔 2》v0.114.0 反编译源码（主工作副本的 `.local/decompiled/`，不入库）。下文写「`类名.成员`」，不写行号以外的长摘录。
- 文案：从本机游戏包里按键名读了少量本地化串（游戏 `release_info.json` 为 v0.114.0）。
- 内核：本分支 `main` 起点的 `sts2-kernel`、`sts2-content`；外壳：`tools/laplace-host`、`tools/laplace-host-spike`；对拍：`tools/lockstep-host`、上游 `upstream/CombatSolver/tools/search/OfflineSearchHarness`。
- 标注：**【读码】** = 读两边源码确认；**【推断】** = 没有验证的判断。

---

## 1. 恐惧模式是什么

### 1.1 定义与读它的地方

- 【读码】`MegaCrit.Sts2.Core.Runs.GameMode` 枚举：`None / Standard / Daily / Dread / Blitz`。官方中文界面名「恐惧」（联机大厅串 `DREAD_MP_LOBBY` = 「恐惧房间」）。
- 【读码】绑定概念只有两个：
  - **`DreadRunModel`**（`Models.Dread`）：一个跑局模型（`RunModel`）。`RunState.CreateShared` 在 `gameMode == Dread` 时把它加进 `RunState.RunModels`，此外再没有别的入口。
  - **领域 `DominionModel`**（`Models.Dread`，12 个子类在 `Models.Dread.Dominions`）：每个首领遭遇用 `EncounterModel.GetDominion()` 返回自己的领域，非首领遭遇返回 `null`。当前领域存在 `RunState.Dominion` 和 `CombatState.Dominion`，注释写明「除 Dread 外应始终为 null」。领域 `ShouldReceiveCombatHooks = true`，作为钩子监听者挂在战斗里。
- 【读码】直接读 `GameMode.Dread` 或 `RunManager.IsDread()` / `AscensionHelper.IsDread()` 的地方，按性质分：
  - 规则：`RunState.CreateShared`（挂 `DreadRunModel`）、13 个怪物类与 `TheKinBoss` 遭遇（第 2.2 节）、`RunManager.ShouldApplyTutorialModifications`（第 4 节）。
  - 开局与大厅：`NDreadScreen`、`StartRunLobby`（强制进阶 10、禁随机角色）、`NCustomRunScreen`（自定义局也强制 10）。
  - 只影响元数据：`ScoreUtility`（结算分数）、`NGameOverScreen`（分数行「x3」）、`ProgressSaveManager.UpdateWithRunData`（恐惧连胜、轮换角色）、`RunRichPresence`、`RunHistory`、`AscensionHelper.GetDreadDescription`（角色头像的规则说明）。
  - 纯界面：`Nodes.Screens.Dread.*`、`NTopBarBossIcon`（显示当前领域）、`CharacterModel.Dread*` 颜色。

### 1.2 怎么进入

- 【读码】解锁：`DreadEpoch`。`ProgressSaveManager.UpdateWithRunData` 在「所有角色的 `MaxAscension ≥ 10`，且本局不是每日 / 自定义局」时结算后发放。
- 【读码】入口三个：
  1. 主菜单单人 / 联机的恐惧按钮 → `NDreadScreen`（注释：「几乎是角色选择界面的复制」）；
  2. 自定义局（`NCustomRunScreen`）的游戏模式下拉框，所有玩家解锁了 `DreadEpoch` 才出现；
  3. 调试：`Bootstrapper` / AutoSlay 的 `DreadRunLauncher`。

### 1.3 与进阶的关系

- 【读码】**恐惧模式把进阶等级钉死在 10，两者是叠加关系**：
  - `NDreadScreen.StartNewSingleplayerRun` / `StartNewMultiplayerRun` 调 `NGame.StartNew*Run(..., GameMode.Dread, ..., 10)`，字面量 10（类里另有常量 `_ascension = 10`）；
  - `StartRunLobby` 切到 Dread 时 `MaxAscension = 10; Ascension = MaxAscension`；`UpdatePreferredAscension` 注释「对每日与 Dread 什么都不做」；
  - 自定义局：`ascensionLevel = (GameMode == Dread) ? 10 : _lobby.Ascension`。
- 【读码】上限：`AscensionManager.GetMaxAllowed`：Blitz 5，其余（含 Dread）10。`AscensionManager` 构造时 Dread 照标准表逐级加 `AscensionLevel` 1..10（`SwarmingElites … DoubleBoss`），只有 Blitz 换表。
- 【读码】规则说明文案（`DREAD_RULE_01..04`，中文版）意思是：①所有进阶调整项启用；②每幕结束时牌组加一张「进阶之灾」；③敌人获得本幕首领的额外能力；④首领更强。代码与这四条一一对应（第 2、4 节），没有文案之外的规则。
- 【读码】游戏代码本身不拦「Dread + 非 10 级」：`RunState.CreateForNewRun` 接受任意 `ascensionLevel`，`AscensionManager.ClampToMode` 只夹到 0..10。强制 10 只在界面 / 大厅层（第 4.3 节）。

### 1.4 独有的开局设置

- 【读码】`NDreadScreen`：
  - 不能改种子：`SeedChanged()` 直接抛 `NotImplementedException("Seed should not be changed in Dread mode!")`；
  - 不收修饰：`BeginRun` 收到非空修饰表只记错误、照样按空表开局；
  - 不能选随机角色：`StartRunLobby.BeginRunLocally` 在 Dread 里遇到随机 / 轮换角色直接抛异常；
  - 「开始轮换连胜」勾选框（`NDreadBeginRotationTickbox`、`RotatingCharacter`）：只决定下一局用哪个角色和连胜怎么记（`ExtraPlayerFields.IsPlayingRotatingCharacter`），不改局内规则。
- 【读码】自定义局里的 Dread 可以带修饰、填种子，但 `isCustomGame = true`，成就与纪元锁定（`GameModeHelper.AreAchievementsAndEpochsLocked`）。
- 【读码】先古之民（Neow）是否出现仍由 `NeowEpoch` 决定（`RunManager.SetStartedWithNeowFlag`），与模式无关；选幕仍用 `act_selection` 种子流（`StartRunLobby.BeginRunLocally`），与标准模式相同。

---

## 2. 战斗内的差别

「开战状态可体现」= 效果在第 1 回合可操作之前就已经落在状态里（能力、牌堆、生命、招式起点），内核只要正确导入；「要专门逻辑」= 战斗中途还会再触发，或数值写在招式里。

### 2.1 领域（12 个，只在本幕的非首领战生效）

【读码】领域的生命周期（`DreadRunModel`）：

- `BeforeActEntered`：取本幕 `SecondBossEncounter ?? BossEncounter` 的领域，`RunState.SetDominion`（第 3 幕双首领时取第二只首领的领域）；`AfterRunLoaded` 读档后重新设一次（领域不进存档）。
- `BeforeRoomEntered`：进入的战斗房若是本幕首领（`BossEncounter` 或 `SecondBossEncounter` 的 ID），把 `RunState` 与 `CombatState` 的领域都清成 `null`，之后本幕不再恢复。**首领战没有领域。**
- `CombatRoom` 与事件战斗（`EventCombatSynchronizer`）建 `CombatState` 时都带上 `runState.Dominion`，所以普通、精英、事件战斗都有领域。
- 基类 `DominionModel`：`AfterRoomEntered` → `AfterEnemiesEnteredCombat(开场敌人)`；`AfterCreatureAddedToCombat`（中途刷出的敌方） → `AfterEnemiesEnteredCombat(该敌人)`；`BeforeCombatStart` → `AfterPlayersEnteredCombat`。子类重写 `AfterRoomEntered` 而不调基类时，开场就不走 `AfterEnemiesEnteredCombat`（瀑布巨人正是这样，避免开场重复施加）。

| 领域（首领 / 所在幕） | 规则（读码） | 开战状态可体现？ | 需要的专门逻辑 |
|---|---|---|---|
| `CeremonialBeastDominion`（典仪兽 / 第 1 幕） | 所有敌人 +1 仪式；中途刷出的敌人也 +1 | 开场部分是 | 刷怪时 +1 仪式 |
| `VantomDominion`（Vantom / 第 1 幕） | 开场敌人滑溜：普通 1、精英 2；中途刷出的敌人 1 | 开场部分是 | 刷怪时 +1 滑溜 |
| `KinDominion`（同族 / 第 1 幕） | 玩家开场 2 虚弱 + 2 脆弱 | 是 | 无（就是普通减益） |
| `WaterfallGiantDominion`（瀑布巨人 / 第 1 幕） | 开场所有敌人爆炸：遭遇怪物槽数 > 1 时 3；单怪弱遭遇 4；单怪精英 7；其余 5。中途刷出的非仆从敌人按同一规则 | 开场部分是 | 刷怪时按遭遇定档施加；爆炸能力本身的死亡伤害 |
| `SoulFyshDominion`（灵魂鱼 / 第 1 幕） | 开战前往抽牌堆随机位置洗入 1 张「呼唤」 | 是 | 无 |
| `LagavulinMatriarchDominion`（乐加维林女族长 / 第 1 幕） | 玩家获得 `LagavulinMatriarchDominionPower`：第一个玩家回合结束时 −1 力量 −1 敏捷，然后移除 | 能力在，触发在后 | 能力的回合末触发 |
| `InsatiableDominion`（贪食者 / 第 2 幕） | 玩家获得 `InsatiableDominionPower`：每个玩家回合结束（`AfterSideTurnEndLate`）受 `2 + 回合数` 点无力量加成伤害 | 能力在，触发在后 | 能力每回合触发 |
| `KnowledgeDemonDominion`（知识恶魔 / 第 2 幕） | 第 1 回合抽牌前（`BeforeHandDraw`，`TurnNumber ≤ 1`）从「懒惰 / 失忆」二选一（`CardSelectCmd.FromChooseACardScreen`），选中的牌执行 `KnowledgeDemon.IChoosable.OnChosen` | 选完后是 | 第 1 回合的选择本身（见第 4.3 节） |
| `KaiserCrabDominion`（凯撒蟹 / 第 2 幕） | 所有敌人 +7 覆甲（单人；联机按人数缩放）；中途刷出的也 +7 | 开场部分是 | 刷怪时 +7 覆甲 |
| `QueenDominion`（女王 / 第 3 幕） | 玩家获得 `YouAreMinePower(3)`：第 2 个玩家回合开始时获得 3 虚弱、3 易伤、3 脆弱，然后移除 | 能力在，触发在后 | 能力第 2 回合触发 |
| `TestSubjectDominion`（实验体 / 第 3 幕） | 所有敌人 +3 力量（永久）；中途刷出的也 +3 | 开场部分是 | 刷怪时 +3 力量 |
| `AeonglassDominion`（永恒之镜 / 第 3 幕） | 玩家获得 `AeonglassDominionPower`：每个玩家回合抽牌前往抽牌堆顶放 1 张「凋萎」 | 能力在，触发在后 | 能力每回合触发 |

- 【读码】文案差异：实验体领域的中文描述写「在战斗的第一回合获得 3 点力量」，代码是开场施加普通的力量能力、不随回合消失；英文描述没有「第一回合」。以代码为准。
- 【读码】`DreadRunModel` 只重写局外钩子（`BeforeActEntered` / `AfterActEntered` / `AfterRunLoaded` / `BeforeRoomEntered`），战斗内不做任何事。

### 2.2 首领更强（`IsDread()` 分支）

【读码】全部写在怪物 / 遭遇类里，只看游戏模式，不看是否有领域。

| 首领（遭遇） | Dread 改动（读码） | 开战状态可体现？ |
|---|---|---|
| 典仪兽 `CeremonialBeast` | 生命 +30；犁地的力量 2→3；被打断进入二阶段时获得 2 仪式（标准 0） | 生命是；其余要招式逻辑 |
| Vantom | 开场滑溜 +2；准备的力量 2→3 | 滑溜是；准备要招式逻辑 |
| 同族 `TheKinBoss` | 随从 2→3 只（另换场景与镜头） | 是（遭遇组成） |
| 乐加维林女族长 `LagavulinMatriarch` | 生命 +22；斩击 2 的伤害与格挡各 +2；减益 −2→−3 | 生命是；其余要招式逻辑 |
| 瀑布巨人 `WaterfallGiant` | 蒸汽增压 3→4 | 要招式逻辑 |
| 灵魂鱼 `SoulFysh` | 呼唤招式多给 1 张「呼唤」进手牌（意图数字 2→3 只是显示） | 要招式逻辑 |
| 贪食者 `TheInsatiable` | 生命 +20；流沙 4→3 | 生命是；流沙要招式逻辑 |
| 知识恶魔 `KnowledgeDemon` | 「解体」伤害表 6/7/8 → 8/9/10 | 要招式逻辑 |
| 凯撒蟹（`Crusher` / `Rocket`） | 两个部位开场各 +14 覆甲；火箭爪伤害 +5 | 覆甲是；火箭爪要招式逻辑 |
| 女王 `Queen` + `TorchHeadAmalgam` | 女王的状态机起点从 `YOU_ARE_MINE_MOVE` 换成独有招式 `DREAD_INITIAL_MOVE`（束缚之链 + 99 脆弱 / 虚弱 / 易伤）；「为我燃烧」力量 1→2；火炬头融合体强力冲撞 +5 | 起点是（意图已定）；其余要招式逻辑 |
| 实验体 `TestSubject` | 激怒 +1；多重爪击次数 3→4；燃烧咆哮力量 +3 | 要招式逻辑 |
| 永恒之镜 `Aeonglass` | 凋萎数 +1，且放进抽牌堆随机位置（标准进弃牌堆） | 要招式逻辑 |

### 2.3 其他战斗相关

| 项 | 规则（读码） | 开战状态可体现？ |
|---|---|---|
| 进阶 10 全开 | 强制 10 级；战斗相关的是 `ToughEnemies`、`DeadlyEnemies`、`TightBelt`（药水栏 −1）等，与标准进阶 10 相同 | 是（内核已按 A10 做和验） |
| 额外的「进阶之灾」 | `DreadRunModel.AfterActEntered`：进入第 2、3 幕时每名玩家牌组加 1 张（加上进阶 5 开局那张，第 3 幕最多 3 张）。牌本身是永恒、不能打出、虚无 | 是（牌组内容） |
| 首领战无领域 | 见 2.1 | 是（快照 `dominionId` 为空） |
| 回合规则、奖励判定 | 没有 Dread 分支（`CombatManager`、`EncounterModel.ShouldGiveRewards`、奖励生成里都没有） | — |

【读码】合计 **27 项**：领域 12、首领加强 12（女王与火炬头算一项）、其他 3。

---

## 3. 内核的覆盖情况

### 3.1 规则实现

【读码】

- 导入：`sts2-kernel/src/snapshot.rs` 读 `gameMode`（`Daily` 映射成 `Standard`）和 `dominionId`，存进 `static_ctx.game_mode` / `static_ctx.dominion_id`；领域作为 `HookListener::Dominion` 排在 `RunModel` 之后（`hooks.rs`），与原版「修饰 → 跑局模型 → 领域」的顺序一致。
- 领域：`sts2-content/src/dread_blitz.rs` 的 `dominion_hook_mask` / `dispatch_dominion_hook` / `resume_dominion_hook_choice` 覆盖全部 12 个：开场（`AfterRoomEntered`）、刷怪（`AfterCreatureAddedToCombat`）、开战前（`BeforeCombatStart`）、第 1 回合二选一（`BeforeHandDraw` + 选择恢复）。瀑布巨人档位 `waterfall_giant_explosive_amount`（3 / 4 / 7 / 5，按 `initial_encounter_monster_count` 与弱遭遇表）、Vantom 档位 `vantom_slippery_amount` 与原版相同。
- 领域能力：`AeonglassDominionPower`、`InsatiableDominionPower`、`LagavulinMatriarchDominionPower`（`powers/batch_a_m.rs`），`YouAreMinePower`（`powers/batch_n_z.rs`，第 2 回合判定一致）；`ExplosivePower`、`SlipperyPower`、`PlatingPower`、`RitualPower` 都在。
- `DreadRunModel`：`run_model_hook_mask` 返回空掩码。原版它只有局外钩子，所以这样是对的。
- 首领加强（逐项对照 2.2 节）：

| 首领 | 内核位置 |
|---|---|
| 典仪兽 | 生命 `monsters/act1.rs`（`monster_initial_hp_range`）；犁地力量 `act1.rs` 的 `PLOW_MOVE`；二阶段仪式 2 `powers/batch_n_z.rs`（犁地能力移除处） |
| Vantom | 开场滑溜 `act1.rs`（开场能力）；`PREPARE_MOVE` 力量 |
| 乐加维林女族长 | 生命、`SLASH2_MOVE` 伤害 / 格挡 +2、减益 −3（`act1.rs`，招式与意图两处） |
| 瀑布巨人 | 蒸汽增压 4（`act1.rs` 五处） |
| 灵魂鱼 | `BECKON_MOVE` 的手牌呼唤（`act1.rs`） |
| 贪食者 | 生命 +20、流沙 3（`monsters/act2.rs`） |
| 知识恶魔 | 解体 `8 + 计数` / `6 + 计数`（`act2.rs`）；原版计数 0..2 时与 8/9/10 相同 |
| 凯撒蟹 | 两个部位开场覆甲 14、火箭爪 +5（`act2.rs`，招式与意图两处） |
| 女王 / 火炬头 | `DREAD_INITIAL_MOVE` 起点与执行、为我燃烧力量 2、强力冲撞 +5（`monsters/act3_shared.rs`） |
| 实验体 | 激怒 +1、多重爪击 4、燃烧咆哮 +3（`act3_shared.rs`） |
| 永恒之镜 | 凋萎 +1、进抽牌堆（`act3_shared.rs`） |
| 同族 3 随从 | 内核不需要：遭遇组成由快照给出 |

- **结论【读码】：27 项里内核没有未实现的规则。** `NUMBERS-AUDIT-2026-11-30.md` 写过「初始生命里的恐惧模式加成没有核对」，这次核对了三项（典仪兽 +30、女族长 +22、贪食者 +20），两边一致。
- 灵魂鱼意图数字 2→3 只是显示，内核没有对应改动。按「意图不影响规则」看不算缺口【推断】。

### 3.2 对拍覆盖

【读码】场景生成：上游 `FuzzScenarioGenerator`（sweep 与 high-risk 两个阶段同一规则）：

- 模式：`i % 5` 为 0、1 → Standard，2、3 → Dread，4 → Blitz；另外前 24 场里奇数场强制 Dread。所以这两个阶段里 Dread 约占 40%【推断：按代码算】。synergy 阶段只有 1 个 Dread 场景模板（`queen_dominion_you_are_mine`）；定向场景缺省 Standard。
- 领域：12 个领域打乱后轮流分给 Dread 场，**每个 Dread 场都有领域**，而且与遭遇随机配对，不管遭遇属于哪一幕。
- 进阶：非 Blitz 场 `i % 4 == 0` 时 10，否则 `i % 3`（0 / 1 / 2）。
- 首领房：`RealCombatDriver` 在「Dread 且指定了领域」时把首领遭遇改按普通房（`RoomType.Monster`）进入，避免原版在首领房卸掉领域。

【读码 + 实测（只读统计清单）】守门语料 `corpus/gatekeeper/manifest.json`（对拍场景的抽样，387 场）里 Dread 173 场：

- 进阶：0 级 49、1 级 44、2 级 44、**10 级 36**（Dread 里真实的进阶档只有 21%）；
- 领域：12 个各 13–17 场；
- 首领遭遇 24 场，**全部带领域**（原版首领战没有领域）；覆盖了 11 个首领，没有凯撒蟹。

【读码】`docs/LOCKSTEP-COVERAGE-2026-11-30.md`：「统治（Dread）12 / 12 在场」；覆盖率按实体统计，**不分模式**，所以从这份文档看不出第 2.2 节的 Dread 分支有没有在 Dread 模式下执行过。

逐项看：

| 项 | 对拍情况 |
|---|---|
| 12 个领域在场 | 已覆盖（文档 100%） |
| 领域刷怪分支（`AfterCreatureAddedToCombat`） | 只有遭遇本身会刷怪时才走，文档没有单列【推断：多数领域碰到过刷怪遭遇，没核】 |
| 知识恶魔领域二选一 | **「失忆」一支从没触发过**：`AMNESIA` 能力在未覆盖清单里，`RELIC-COVERAGE-2026-12-01.md` 记为「知识恶魔统治开局二选一里的『失忆』」。另外开局选择发生在抓根之前（对拍「抓取发生在真游戏出牌阶段，没有开局停在待选项的场」），内核的 `resume_dominion_hook_choice` 这条路径从没被对拍过 |
| 女王 `DREAD_INITIAL_MOVE` | 招式已覆盖（不在未覆盖清单里）；女王后续的 `ENRAGE` / `EXECUTION` / `OFF_WITH_YOUR_HEAD` 未覆盖（不分模式） |
| 实验体燃烧咆哮（Dread +3） | `BURNING_GROWL_MOVE` 未覆盖 |
| 其余首领加强 | 招式在场，但是否在 Dread 下执行看不出来 |
| 「Dread + 进阶 10 + 首领房 + 无领域」这种真实组合 | **生成器结构上产生不了**：Dread 场都带领域，首领还会被改成普通房 |
| 「领域 + 本幕遭遇」的真实配对 | 随机配对是它的超集，覆盖到了【推断】 |
| 额外的进阶之灾 | 牌组内容，进阶之灾本身在标准 A5 以上一直存在 |

`docs/KNOWN-ISSUES.md` 里没有与 Dread / 领域相关的条目【读码】。

---

## 4. 局外的差别

【读码】按 `GameMode` 分支逐项查了 `RunManager`、`RunState`、`ActModel`、地图（`ActMap` / `MapPointTypeCounts`）、事件（`Models.Events`）、奖励（`EncounterModel`、`RewardsSet`、`CardFactory`、稀有度表）、商店（`MerchantInventory` / `MerchantRoom`）、休息处、先古之民（`AncientEventModel`）、遗物 / 卡牌 / 药水池（`RelicModel` / `CardModel` / `PotionBelt`）：除下表外，**所有模式分支都只区分 Blitz**，Dread 与标准走同一条路。

| 环节 | 与标准进阶 10 的差别 | 原版位置 |
|---|---|---|
| 开局 | 强制进阶 10、不能改种子、无修饰、不能随机角色（都在界面 / 大厅）；跑局模型多一个 `DreadRunModel` | `NDreadScreen`、`StartRunLobby`、`RunState.CreateShared` |
| 选幕、先古之民 | 无差别 | `StartRunLobby.BeginRunLocally`、`RunManager.SetStartedWithNeowFlag` |
| 地图生成 | 无差别（只有 Blitz 换 `BlitzActMap`）；精英数量由进阶 1 决定 | `RunManager.GenerateMap`、`MapPointTypeCounts` |
| 遭遇池与顺序 | 抽取规则无差别（`ActModel.GenerateRooms` 只看 `isBlitz`）。**首领与事件的「发现顺序」调整只在标准模式做**：`ShouldApplyTutorialModifications` 在 `GameMode != Standard`、自定义局或 `TestMode.IsOn` 时返回 false，所以 Dread 永远不按发现顺序改首领与事件 | `RunManager.GenerateRooms`、`ActModel.ApplyDiscoveryOrderModifications` |
| 精英 / 首领 | 选法无差别（进阶 10 双首领照常）；首领本身加强（第 2.2 节）；当前幕领域由首领决定 | `RunManager.GenerateRooms`、`DreadRunModel.ApplyCurrentDominion` |
| 事件池 | 无差别；事件战斗带领域 | `EventCombatSynchronizer` |
| 奖励（卡 / 遗物 / 药水 / 金币） | 无差别（贫困、稀缺等按进阶） | `EncounterModel`、`CardRarityOdds` |
| 商店、休息处 | 无差别 | `MerchantInventory`、`MerchantRoom` |
| 换幕 | `BeforeActEntered` 换领域；`AfterActEntered`（第 2、3 幕）加进阶之灾；先古之民回血规则与标准一样（进阶 2 起回缺失生命的 80%） | `DreadRunModel`、`AncientEventModel.BeforeEventStarted` |
| 整局结束 | 结束条件无差别；结算只多分数倍率与恐惧连胜 / 轮换记录 | `ScoreUtility`、`ProgressSaveManager.UpdateWithRunData` |
| 随机数流 | 局外没有新消耗：`DreadRunModel` 与各领域不碰局外随机数流。局内有差别：灵魂鱼领域的随机插牌、同族多一个随从等会改变战斗随机数的消耗【推断：不影响局外流】 | 同上 |
| 存档 / 读档 | `SerializableRun` 只存 `GameMode`、不存领域；读档时 `RunManager.InitializeSavedRun` → `RunModel.OnRunLoaded` → `DreadRunModel.AfterRunLoaded` 重新设当前幕领域 | `RunManager.InitializeSavedRun` |

### 4.1 外壳必须专门处理的

1. **建局参数**【读码】：`RunShell.StartNew` 现在写死 `GameMode.Standard`（`tools/laplace-host-spike/RunShell.cs`）。外壳不走 `NDreadScreen`，进阶 10 的强制、不收修饰都要外壳自己保证（游戏代码不拦 Dread + 非 10 级）。改成传 `GameMode.Dread` 后，`DreadRunModel` 由 `RunState.CreateShared` 自动挂上，领域、进阶之灾都由真游戏代码执行，外壳不必重写这些规则。
2. **换幕**【读码】：`tools/laplace-host` 现在一局只走第 1 幕（遇到换幕记「换幕（不应出现）」）。恐惧模式的规则一半在换幕上（换领域、加进阶之灾），所以必须走完换幕；`laplace-host-spike` 的 `SmokeRunner` 与 `RunShell.Settle` 已经有换幕路径（`ActChangeSynchronizer.SetLocalPlayerReady`）。
3. **知识恶魔领域的开局二选一**【读码】：发生在第 1 回合抽牌前，早于外壳抓根（`SpikeCombat` 等到「第 1 回合可操作」才抓）。这时生效的选牌器是外壳的 `PolicySelector`，规则是「取前 max(min,1) 张」，也就是**永远选懒惰**。这是一个真决策，现在由占位策略替求解器做了。只有第 2 幕首领是知识恶魔时出现，但该幕每场非首领战都有。
4. **读测试模式的分支**【读码】：`ShouldApplyTutorialModifications` 同时看 `TestMode.IsOn` 和模式。外壳开着测试模式，标准模式下本来就不做发现顺序调整，所以这一条在外壳里 Dread 与标准一致，不用改。`DreadRunModel`、领域类和 Dread 首领分支里都没有读 `TestMode` 的地方。
5. **写盘**【读码】：恐惧连胜写在 `ProgressSaveManager.UpdateWithRunData`，经由 `SaveManager.UpdateProgressWithRunData`，冒烟的 `SmokeWriteGuard` 已经拦了这个入口。`NDreadScreen.UpdateProgressForRotation` 只在界面里调，外壳不碰。
6. **只靠界面执行的约束**【读码】：进阶 10、禁随机角色、禁种子、禁修饰，全在界面 / 大厅（第 1.4 节）。恐惧模式没有其他独有界面流程（Blitz 才有专用商店和地图界面）。

---

## 5. 对求解器目标的影响

- 【读码】战后回血、生命上限、药水、金币的规则没有 Dread 分支：回血来源（先古之民 80%、休息处、遗物）、药水栏（进阶 4 −1）、金币用途（商店、移除价）与标准进阶 10 相同。
- 【读码】幕与终局结构相同：3 幕，第 3 幕双首领（进阶 10），第二只首领打完整局结束。求解器的 `BossHpRelief`（`sts2-search/src/eval.rs`：`act_index < 2` → 幕末首领，第 3 幕非最终首领 → `None`，否则 → 最终首领）在 Dread 下分类照样正确。
- 【读码】首领战没有领域，所以首领根的规则是「首领加强 + 进阶 10」。
- 【推断】折算的结构仍成立，数值可能要重标：
  - `hpCentiPerPoint` 三档（100 / 35 / 20）与 `RESOURCE-PRICING-2026-12-01.md` 里写死的首领中途折算（/4、/5）、最终首领药价 50：前提是「幕末回血 80%、最终首领后不再有战斗」，这两条在 Dread 下不变，所以结构成立。
  - 但非首领战每场多了领域伤害（贪食者每回合 2 + 回合数、女王第 2 回合三重减益等），下一幕牌组还多一张进阶之灾，**同样的剩余生命与药水在 Dread 下更值钱**。普通档生命权重、药价都是按标准模式调的，在 Dread 下大概偏低。
  - 幕末首领档 35（「下一幕开局回 80%」）受影响较小，因为回血规则没变。
- 【推断】领域的持续效果（贪食者、凋萎、易伤等）由内核在搜索里模拟，求解器自然看得见。不需要按模式另加评估项，要调的只是跨战资源的价格。

---

## 6. 结论清单

### 6.1 外壳从标准扩到恐惧模式（按工作量从小到大）

1. 【读码】`RunShell.StartNew` 加游戏模式参数：Dread 时强制进阶 10、修饰为空；战斗日志、局外轨迹、语料清单记模式与当前领域（`RunState.Dominion`）。几十行。
2. 【读码】每场抓根时核对 `dominionId`：首领房应为空、非首领房应为本幕首领的领域。上游 `InCombatLiveStateCapturer` 已抓 `state.Dominion`，只需加断言。
3. 【推断】第 1 幕跑通后先做一轮 Dread 冒烟：只改模式，走到第 1 幕首领为止，看导入、回放、领域效果都正常。
4. 【读码】知识恶魔领域的二选一交给求解器：例如在 `BeforeHandDraw` 前停住，对两个选项各抓一个根分别求解，取分高的；或者先把占位策略改成可配置。中等工作量，涉及抓根时机。
5. 【读码】放开换幕（Step 1 的「只走第 1 幕」限制），把第 2、3 幕的进阶之灾和领域切换纳入整局冒烟。工作量主要在 Step 2 本身，不是 Dread 特有的。
6. 【推断】按 Dread 重标跨战资源价格（第 5 节）：Dread 整局数据积累起来之后再做。

### 6.2 内核

- 【读码】没有要补的规则。
- 建议的验证（定向对拍，用 `TargetedScenarios.cs` 已有的 `mode` / `dominion` / `ascension` 字段）：
  1. **12 个首领 × Dread × 进阶 10 × 首领房 × 无领域**。注意：`RealCombatDriver` 在 Dread 下 `EnterAct(0)` 会自动挂第 1 幕领域，原版只在「进入的首领是本幕首领」时卸掉。所以要么把遭遇设成该幕的 `BossEncounter`，要么在驱动里显式 `SetDominion(null)`【推断】；
  2. **知识恶魔领域选「失忆」**：需要抓根早于第 1 回合抽牌，或在第 1 回合开始前停在待选项，否则内核的选择恢复路径永远测不到；
  3. 12 个领域 × 进阶 10 × 本幕遭遇（含会刷怪的遭遇），补足 Dread 下真实档的样本；
  4. 覆盖统计加「按模式」口径（`LockstepCoverage.cs` 已在步边界记 `dominion`，再加 `gameMode`），才能回答「Dread 分支在 Dread 下执行过没有」。

### 6.3 「比进阶 10 更难」取哪一档（留给用户定）

【读码】官方的恐惧模式只有一档，没有自己的难度参数：

| 选项 | 含义 | 是否官方 |
|---|---|---|
| A. 恐惧模式（= 进阶 10 + 4 条恐惧规则），单人，无修饰 | 恐惧界面开局的唯一结果，也是排名、连胜的口径 | 是，唯一官方档 |
| B. 自定义局里的恐惧模式 + 修饰 | 仍是进阶 10，再叠自定义修饰，可以更难；但 `isCustomGame`，成就与纪元锁定 | 半官方（自定义局） |
| C. 恐惧规则 + 低于 10 级（外壳自己构造） | 游戏代码不拦，但任何界面都开不出来，比 A 容易 | 否，只适合当过渡台阶 |
| D. 轮换连胜 | 只换角色和记分方式，规则同 A | 规则同 A |

【推断】用户说的「比进阶 10 更难」对应 A。需要用户确认的只有：要不要做 B（如果要，修饰种类另外审）；要不要用 C 当过渡。

### 6.4 没读到或没把握的地方

- 【推断】领域在战斗里同时出现在 `RunState` 与 `CombatState` 两个监听表里，原版会不会对同一个钩子调两次，没有读到 `Hook` 分发的去重逻辑。对拍 0 发散说明至少开场效果没有重复，但没有专门核。
- 【推断】知识恶魔领域在外壳里永远选懒惰，这一点是按 `PolicySelector` 的代码推出来的，没有跑外壳验证；联机不在范围内。
- 【推断】第 3.2 节 Dread 约占 40% 是按生成器代码算的；1131 场对拍的按模式分布，文档没有给出，这里没有重跑统计。
- 【读码，顺带核了一处】内核读知识恶魔计数用的键是 `KnowledgeDemon._curseCounter`，原版字段名是 `_curseOfKnowledgeCounter`。上游抓取（`InCombatLiveStateCapturer.PrivateState.cs`）已把后者写成前者的键，所以没有问题。
- 进阶之灾加入牌组时会调 `CardCmd.PreviewCardPileAdd`（显示用），与事件加诅咒同一路径，外壳里应当无害【推断：外壳已跑过加诅咒的事件，但没核过换幕时的这一处】。
- 本地化只按键名读了恐惧相关的少量串，没有对全部语言核对。
