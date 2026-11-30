# 社区对局包忠实恢复成原局，及原局上的 C# vs Rust 求解器对比（2026-11-30）

对象：65 场社区公开对局（23 个批次包、80 份报告按 `sessionId` 去重），录制于 v0.111.0（CombatSolver 0.44–0.50）；本机游戏 v0.114.0；上游模组 1.0.6（现成构建产物，没有重建，上游被跟踪文件 `git status` 为空）；Rust 用本工作副本 `target/release/sts2`（`main` 上构建，五个内核包没改）。下文除标「推断」的地方外都是实测。

前作：`docs/BUNDLE-RESTORE-PROBE-2026-11-30.md`（可行性探查，结论是「只差牌序和洗牌流」）、`docs/VERSUS-2026-11-30.md`（随机阵容上的对比）。

## 结论

- **恢复**：65 场里 64 场恢复到第 1 回合可操作。其中 **40 场与包里第 1 回合检查点逐字段完全一致**（含手牌/抽牌堆逐张顺序、全部随机数流），**17 场牌序完全一致、只剩同一张牌的定义差异**（推断为版本差，如 `Repeat` 改名 `HitCount`），6 场有别的差异，1 场包里没有第 1 回合开局检查点。63 场（有参照的全部）手牌、抽牌堆、弃牌堆、消耗堆逐张顺序全部一致。
- 关键一步是在**开战洗牌之后、第 1 回合抽牌之前**按包里 `combat_start` 快照重排抽牌堆并覆盖洗牌流，然后让 v0.114.0 自己抽牌、自己做回合开始效果。49 场只靠这一步就完全一致或只剩版本差（没有任何其它纠正）。
- **导出**：64 个根（`corpus/restored/roots/`）与 62 个宿主请求（`host-requests/`）；Rust 内核能导入 63 个。
- **对比（30 秒、并行度 4、单次、高负载）**：63 场里只有 1 场撞时间上限（两边都撞）。其余「两边都自然搜完、都有裁判结局」的 54 场：**C# 更好 26、Rust 更好 12、相同 16**；折算终局生命合计 C# 1956 / Rust 1754（差 202）；胜场 53 / 52。比随机阵容那次（46 场里 35 场三方相同、C# 合计多 40）分化大得多，C# 的优势也大得多。
- 与包里记录的旧求解器同口径并排（仅供参考）：在第 1 回合根上，当前 C# 在 60 场里 50 场好于旧求解器当年的预测，Rust 在 51 场里 34 场好于旧求解器。

## 1. 恢复漏斗

| 步骤 | 场数 | 丢掉的 | 原因 |
|---|---|---|---|
| 批次包 → 报告 | 23 → 80 | 0 | |
| 按 `sessionId` 去重 | 65 | — | 同一场对局出现在多个包里 |
| 恢复到第 1 回合可操作 | **64** | 1 | `Q003-O006`：开战时 `GAMBLING_CHIP` 的选择回填失败（`recorded_choice_card_not_found:DEFEND_REGENT+1`）。录制里这次选择什么也没选（描述 `indexes=` 为空），解码出的却是一张牌。推断：选择结果按原生网络编号解码，v0.114.0 的战斗内牌编号与录制时不同。选择器在上游私有方法里，没改 |
| 包里有第 1 回合开局的检查点 | 63 | 1 | `Q003-O008`：第一个可搜索检查点在玩家手动打完第 1 回合之后；只核对了开战时状态（另列） |
| 第 1 回合逐张牌序一致 | **63** | 0 | |
| 第 1 回合逐字段完全一致（`exact`） | **40** | | |
| 完全一致或只剩牌定义差异（`versionOnly`） | **57** | 6 | 见第 3 节 |
| 导出根 | 64 | 0 | 全部停在出牌阶段（`Phase=Play`），没有待选项，不存在「导出后变成另一场战斗」的问题 |
| Rust 内核能导入（`sts2 step`，不带动作） | 63 | 1 | `Q001-Q02`：玩家带了内容模组 AncientAffection 的遗物，v0.114.0 里换成 `DEPRECATED_RELIC`，Rust 报 `unsupported Relic` |
| 有宿主请求 | 62 | 2 | `Q008-O034`、`Q010-O042`：偷窃型敌人，策略 `PreserveResources`，上游 `PolicyMapper` 设计上交给 C# |
| 参与对比 | 64（C#）/ 62（有 Rust 请求） | | |

存档迁移：4 场（`Q003-O007`、`Q008-O033`、`Q011-O047`、`Q012-O054`）的存档是 v0.111.0 的自定义模式（`game_mode=custom`，没有任何修饰），v0.114.0 的 `GameMode` 只有 standard/dread/blitz，反序列化直接失败。改成 standard 写一份副本再恢复，4 场都是 `exact`（战斗内只有 `RunState.GameMode` 这一个字段不同，比较里归为「存档迁移」类）。

## 2. 怎么恢复的

1. **上游恢复流程**：反射调用上游宿主 `PlayerBeatReplayRunner.LoadBundle` 与 `RestoreBundleToTurn1Playable`（源文件链接进本程序集，不改上游）：origin.save 直接反序列化 → `RunState.FromSerializable` → `SetUpSavedSingleplayer` → `EnterRoomDebug`，真游戏自己开战、抽牌，开战选择用 `events.jsonl` 回填。存档层是 `GameBootstrap` 的 `MemorySaveStore`，`ShouldSave=false`（重新读码确认过；新写的部分只读包内文件、只写 `--out`）。
2. **第零级（`CombatManager.CombatSetUp`）**：开战洗牌（`PopulateCombatState`）之后、开战钩子之前，按 `combat_start` 快照的抽牌堆顺序重排（按牌 ID + 升级 + 附魔 + 苦痛 + 入组层数匹配，匹配不上依次放宽到 ID+升级+附魔、只看 ID），覆盖洗牌流。目的是让开战钩子里「从抽牌堆挑牌」的效果在同一顺序上挑。
3. **第一级（`CombatManager.CombatBegan`）**：开战钩子之后、第 1 回合 `StartTurn`（固有牌置顶、抽牌、回合开始钩子）之前，正是包里 `combat_start` 抓状态的时点。再严格重排一次；按 `combat_start` 的 run-state 覆盖全部跑局随机数流；`STONE_CRACKER` 这类开战随机升级挑中的牌两版不同时，按位置把升级次数对齐（低了补升级；高了按录制次数新造一张、沿用原牌的 DeckVersion 与入组层数）。
4. 之后由 v0.114.0 自己抽牌、做回合开始效果，直到第 1 回合可操作。
5. **第二级（只在第 1 回合仍对不上时）**：四个牌堆合起来跨堆挪回录制位置；战斗中生成的牌（入组层数为空）两版生成结果不同就换成录制的那张；按第 1 回合 run-state 覆盖随机数流；按录制恢复费用修正。

各级做了什么逐场记在 `manifest.json` 的 `corrections`。实测分布：

| 纠正 | 场数 | 说明 |
|---|---|---|
| 无（只靠重排抽牌堆 + 洗牌流） | 54（其中 exact 34、versionOnly 15、partial 4、noTurn1Ref 1） | |
| 开战升级对齐 + 开战随机数流对齐 | 4（`Q001-Q02`、`Q011-O046`、`Q011-O048`、`Q013-O058`） | 都有 `STONE_CRACKER`。两版挑牌消耗 `combat_card_selection` 的次数不同（录制比 v0.114.0 多 11–16 次）；即使抽牌堆顺序相同，v0.114.0 也挑中别的牌。推断：该遗物的挑牌实现改了 |
| 存档迁移 | 4 | 见上 |
| 第 1 回合跨堆挪牌 | 1（`Q001-Q07`） | 开战 `TOASTY_MITTENS` 选择消耗一张牌：回填按牌名+升级挑了另一张同名同升级的牌（入组层数不同），挪回后 exact |
| 第 1 回合替换生成牌 + 随机数流 + 费用 | 1（`Q010-O045`） | `VEXING_PUZZLEBOX` 开战随机加入手牌的牌两版不同（录制 `IMPERVIOUS`，v0.114.0 生成 `BRAND`），`combat_card_generation` 消耗 271 / 195 次。推断：随机卡池或生成实现改了 |

`up_front`、`unknown_map_point`、`treasure_room_relics` 三条流上游流程本来就按 `combat_start` 覆盖，不算纠正。

## 3. 逐字段核对

核对对象是包里第 1 回合检查点（事件游标等于开战时回放掉的事件数；开战选择后的系统 `ResumeAction` 不算推进）。两份材料：

- **replay-state 结构化比较**：用模组自己的 replay-state 抓取器（`CombatBugReportExporter.CaptureReplayState`，与包里 replay-state 同一份代码，1.0.6 版）抓当前状态，与包里的按字段名逐项比。覆盖续用戳没覆盖的：牌的附魔/苦痛/升级/费用（含本地修正、临时星耗）/关键词/全部私有字段、遗物私有计数、药水、生物与能力及其私有字段、玩家与跑局随机数流、牌堆逐张顺序。
- **续用戳按字段比**：0.4x 与 1.0.6 的戳写法不同，先规范：1.0.6 多出的 9 个字段只列不比；单牌写法去掉 1.0.6 才有的「本回合额外重放」「keywordsAdded/Removed/dupe」「cost-state」、两版写法不一的星耗段与附魔尾巴；第 7 段 0.4x 是「本回合会保留（含保留关键词）」、1.0.6 只记单回合保留，牌带 Retain 关键词时不比；`relicCounters` 去掉 1.0.6 才写的全 0 项。数值一律不规范。

结构化比较里归为噪声、不计入等级的类别（数量为 64 场合计里出现过的）：模型表排序号（版本新增模型后整体后移）、懒加载缓存与界面文案/图标路径（离线宿主没读过界面）、`ActFloor`（不经过地图点进房，为 0；`totalFloor` 一致）、战斗内部的「全部牌」登记表（挂在每个生物的 `CombatState` 引用下，含已离场牌）、怪物招式状态机与牌动态变量的**定义**（两版不同）、`NextRoomId`、存档迁移的 `GameMode`。

### 等级分布

| 等级 | 场数 | |
|---|---|---|
| `exact` | 40 | 结构化与续用戳都没有差异 |
| `versionOnly` | 17 | 牌序一致，只剩同 ID 同升级同位置的牌定义差异：`Repeat`→`HitCount`（`FIGHT_ME`、`RICOCHET`、`SWORD_BOOMERANG`、`EXTERMINATE`、`CONFLAGRATION`、`SOVEREIGN_BLADE`、`REFRACT`）、`FIEND_FIRE` 多了 `CalculationBase/Extra`、`DISMANTLE` 多了 `HitCount`、`EXPECT_A_FIGHT` 变量重做、`SPEEDSTER` 2→3 |
| `partial` | 6 | 见下 |
| `noTurn1Ref` | 1 | `Q003-O008` |
| `failed` | 1 | `Q003-O006` |

`partial` 逐场：

| 场 | 差异 | 判断 |
|---|---|---|
| `Q001-Q02` | 模组遗物 → `DEPRECATED_RELIC` | 内容模组没有加载（离线宿主不加载第三方模组），不是恢复问题 |
| `Q006-O025` | `totalFloor` 43 → 44 | 原因没查清；会进宿主元数据 `TotalFloor` |
| `Q007-O028` | `totalFloor` 37 → 38；一个 `AXEBOT` 生命 80/81 → 79/80 | 同上；生命差 1 推断与开局掷骰有关，没查清 |
| `Q008-O035` | 敌人一个能力 `PLATING_POWER 4` 没有，多了 `RETAIN_HAND_POWER 1` | 推断为版本差（怪物定义），没反编译核对 |
| `Q009-O040` | `MEMENTO_MORI` 费用 1→3、目标、变量、`Sly`；`PHANTOM_BLADES` 9→8 | 版本差（`corpus/community` 也记过 `MEMENTO_MORI`）；因为改的是费用与目标，没归入 `versionOnly` |
| `Q011-O046` | 一张手牌的本地费用修正到期方式「回合结束/打出时」→「战斗结束」，临时星耗的两个清除标志相反 | 同一个开战效果两版写法不同（推断版本差）；没有强行按录制改，保持 v0.114.0 自己的结算 |

开战时（`combat_start`）的辅助核对：64 场里 30 场零差异，其余是格挡、召唤物登场、遗物状态、苦痛等在「开战那一刻」的时点差（探查文档已记录同类现象，到第 1 回合可操作时一致），不作为等级依据。

### 牌序与洗牌：做到了什么、意味着什么

- 第 1 回合的手牌与抽牌堆逐张顺序：63/63 一致；洗牌流（及全部跑局随机数流）：63/63 一致。
- **之后的洗牌不会和原局一样**：洗牌流状态与原局相同，但 v0.114.0 的洗牌实现消耗随机数的方式与 v0.111.0 不同（探查文档的计数规律：录制从存档到开战消耗「牌组张数 − 1」次，v0.114.0 消耗 1 次；推断，没反编译核对）。所以第一次洗牌之后的牌序与原局不同。
- 对求解的意义：第 1 回合起手、抽牌堆顺序、敌人首招与原局相同，求解器面对的是原局的同一个局面；多回合计划里「洗牌之后」的部分两个求解器都按 v0.114.0 的规则预测，所以和原局实际发生的不同，但对两个求解器是公平的。

## 4. 原局上的 C# vs Rust（30 秒档）

做法同 `docs/VERSUS-2026-11-30.md`：同一个恢复出的真实根，C#（`HotSearchCoordinator`，模组默认设置，最长求解 30 秒、并行度 4）与 Rust（`sts2 solve-host`，上游 `PolicyMapper` 映射的生产配置）各自求解，C# HotKernel 当裁判；两边紧挨着跑、逐场交替先后。

**运行条件**（按协调者的通知调整）：用户准备开低电量模式，机器负载很高，**只跑了 30 秒一档、一遍，没跑 5 秒档**。负载：开跑前 1 分钟均值 78，结束时 31（12 核）；全程 653 s。另有一次中途放弃的运行（为加「预测战损」字段重编译，跑了 11 场后停掉重跑），结果没用。**一切按墙钟计的数字都只是高负载下的初步数字，需在机器空闲、关闭低电量模式后重跑**。

### 撞时间上限的场（不计入胜负与合计）

63 场（`Q003-O006` 恢复失败，不在内）里只有 1 场撞上限，远少于三分之一：

| 场 | 谁撞 | 情况 |
|---|---|---|
| `Q011-O046` 储君 vs `TEST_SUBJECT_BOSS` | 两边都撞 | C# 30 029 ms（`TimeLimit`），打赢剩 43；Rust 30 381 ms，路线被裁判拒绝（`replay_choice_mismatch`，见下） |

另外 `Q010-O041`（铁甲 vs `HUNTER_KILLER_NORMAL`）的 Rust 子进程**没有按请求的整体超时（35 s）退出**，跑了 274 s 才被我加的看门狗杀掉（退出码 143，记为 `process_error`）。游戏内桥接会在整体超时后放弃 Rust、回退 C#；离线对比原来没有这层，现在 `VersusRunner` 补了「整体超时 + 10 s 杀进程」（已编译，**没有再跑验证**）。这场的 C# 14 257 ms 自然搜完。

### 两边都自然搜完的场

| 视角 | 场数 | C# 更好 | Rust 更好 | 相同 | 胜场 C# / Rust | 折算合计 C# / Rust |
|---|---|---|---|---|---|---|
| 裁判（两边都有裁判结局） | 54 | **26** | 12 | 16 | 53 / 52 | **1956 / 1754** |
| 游戏内（Rust 被拒/失败时用同场 C# 代替） | 63 | 26 | 12 | 25 | 62 / 61 | 2207 / 2005 |

求解耗时中位数（自然搜完的场，高负载、仅供参考）：C# 1371 ms，Rust 681 ms。节点数中位数：C# 71 744，Rust 73 021。

Rust 没有裁判结局的 9 场（不含撞上限的 `Q011-O046`）：

| 原因 | 场 |
|---|---|
| 没有请求（`PreserveResources` 交给 C#） | `Q008-O034`、`Q010-O042` |
| `rust_failed: model_unmapped`（`DEPRECATED_RELIC`） | `Q001-Q02` |
| `rust_failed: projection_unsupported`（`unsupported PotionAutoplayChoice: CARD.PREPARED`） | `Q009-O040` |
| 子进程不退出、被杀（`process_error`） | `Q010-O041` |
| 被裁判拒绝 `replay_state_divergence` | `Q011-O047`（Rust 自称剩 43，HotKernel 回放剩 2）、`Q012-O051`（手牌数 3 / 0，Rust 自称输、回放也输） |
| 被裁判拒绝 `replay_choice_mismatch` | `Q012-O054`（HotKernel 要的 `HandCard` 选择 Rust 轨迹里没有）、`Q013-O058`（`GeneratedCard` 选择缺失） |

（`Q011-O046` 也是 `replay_choice_mismatch`：`THINKING_AHEAD` 的来源牌堆 Rust 说手牌、HotKernel 说抽牌堆。）合计被拒 5 场、失败 3 场、无请求 2 场，比随机阵容那次多（推断：真实牌组里选择类、生成类牌多）。

### 差距最大的几场（自然搜完、两边都有裁判结局）

| 场 | C#（胜/生命/用药 → 折算） | Rust | 差 | 备注 |
|---|---|---|---|---|
| `Q001-Q01` 故障机器人 vs `THE_INSATIABLE_BOSS` | 胜 85/0 → 85 | **负** → −18 | −103 | Rust 588 ms 就停在 `DeathOnly`（只找到死路）；C# 升级到第 2 阶段后无伤打赢。推断：生产配置的 Rust 没有 C# 的自适应升级 |
| `Q015-O070` 故障机器人 vs `AEONGLASS_BOSS` | 56 | 34 | −22 | |
| `Q012-O055` 储君 vs `THE_INSATIABLE_BOSS` | 36 | 16 | −20 | |
| `Q001-Q07` 亡灵 vs `AEONGLASS_BOSS` | 27/2 瓶 → 9 | 45/2 瓶 → 27 | +18 | Rust 最好的一场 |
| `Q001-Q03` 静默 vs `AEONGLASS_BOSS` | 25 | 40 | +15 | |
| `Q006-O022` 铁甲 vs `WATERFALL_GIANT_BOSS` | 5 | 18 | +13 | |

C# 更好的 26 场里 exact 15、versionOnly 7；Rust 更好的 12 场里 exact 7、versionOnly 5。

### 与随机阵容那次对照

随机阵容（`docs/VERSUS-2026-11-30.md`，30 秒档）：46 场里 35 场三方结果相同，C# 合计多 40 点。真实原局：54 场里只有 16 场相同，C# 合计多 202 点，C# 更好的场数是 Rust 的两倍多。真实局面更能拉开差距；方向与上次一致（C# 略好 → C# 明显更好），Rust 被拒/失败的场也明显变多。撞时间上限反而很少（1/63）。

## 5. 与包里记录并排（仅供参考）

口径：包里 `searchResults` 的「预测战损 + 9 × 用药」与当前求解器 `SolverResult` 的同名字段（`ProjectedBattleHpLost`，已发生 + 路线预计累计，毛战损）同口径，越小越好；预测阵亡比任何打赢都差。数字来自 v0.111.0 的游戏数值与 0.44–0.50 的旧求解器，「更优路线」很多从第 2 回合以后比起，只能当参考。（不用折算终局生命并排：预测战损是毛战损，`Q003-O009` 预测 91 > 开战生命 79 仍是打赢，换算出的终局生命只是下界，见 `manifest.json` 的 `foldedLowerBound*`。）

| 比较 | 场数 | 当前更好 | 相同 | 当前更差 |
|---|---|---|---|---|
| C# vs 旧求解器（同一个第 1 回合根） | 60 | 50 | 2 | 8 |
| Rust vs 旧求解器（同一个第 1 回合根） | 51 | 34 | 3 | 14 |
| C# vs 「更优路线」（也从第 1 回合比） | 9 | 1 | 0 | 8 |
| Rust vs 「更优路线」（也从第 1 回合比） | 9 | 1 | 0 | 8 |
| C# vs 「更优路线」（从第 2 回合以后比，起点不同） | 54 | 16 | 11 | 27 |
| Rust vs 「更优路线」（同上） | 45 | 9 | 5 | 31 |

包里旧求解器在第 1 回合根上的预测有 8 场是阵亡、3 场没有记录。读法：当前两个求解器相对当年的旧求解器多数更好；但多数场没追上「更优路线」——后者大多是玩家手动走了前几回合后重新预测的（而且是在原局的真实后续洗牌上），起点和信息都不同，不能据此说当前求解器差。

## 6. 局限与最不确定的地方

- 只有第 1 回合一致；之后的洗牌按 v0.114.0 实现，和原局不同（第 3 节）。
- `versionOnly` 与 `partial` 里「推断为版本差」的条目没有逐个反编译两版核对。
- 开战升级对齐、换生成牌、第二级跨堆挪牌是**人为纠正**：结果是录制的状态，不是 v0.114.0 从存档自然算出的状态（共 6 场，`corrections` 里逐条可查）。
- `Q006-O025`、`Q007-O028` 的 `totalFloor` 差 1 原因没查清，会影响依赖楼层的宿主元数据。
- 对比只有一档、一遍、高负载；时间相关的数字（耗时、撞上限与否）不可靠，需在机器空闲、关闭低电量模式后重跑。`Q010-O041` 的 Rust 不退出用外部看门狗处理（45 s 阈值，实际 274 s 才被发现杀掉）；新加的宿主内超时没跑过。
- 离线宿主跳过了游戏内的 Rust 准入检查（会段错误），本该被排除的场也交给了 Rust。

## 7. 安全与可复现

- 恢复全量共跑了 7 次（逐步加纠正），另有小样本与 1 次冒烟、2 次 30 秒对比（一次放弃）；每次运行前 `pgrep -x SlayTheSpire2` 均无游戏进程；`run.sh` 前后清单（存档目录 4921 项、游戏 mods 目录 503 项、CombatSolver/Sentry 用户目录 74 项）**每次都无差异**。
- 上游副本的 `.local/offline-harness/` 仍只有原来的 `hot-parity/`（模组日志写在各次 `--out/logs`），`$TMPDIR` 没有 `combatsolver-replay-*` 临时目录（只传目录不传 zip）。
- 对局包只读取：由 `tools/restore_bundles.py extract` 逐成员校验路径与大小，解到 `target/restore/bundles/<批次>-<条目>/`（各自新建），不执行包里任何内容。
- 命令见 `tools/lockstep-host/README.md`「恢复社区对局包」；对比：

```bash
tools/lockstep-host/run.sh versus-restored-t30 --versus --bundles $PWD/target/restore/bundles --budget-s 30 --dop 4 --configs cs,rust-prod --sts2 $PWD/target/release/sts2 --out $PWD/target/lockstep/versus-restored-t30
python3 tools/lockstep-host/versus_report.py target/lockstep/versus-restored-t30/results.jsonl --manifest corpus/restored/manifest.json
```
