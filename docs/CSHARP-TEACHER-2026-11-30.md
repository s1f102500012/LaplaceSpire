# 以 C# 求解器为老师：Rust 在哪一步、哪类决策上没走出同样好的路线（2026-11-30）

对象：`corpus/restored/` 的社区原局（64 个第 1 回合真实根，v0.114.0 真游戏逻辑恢复）。C# = 上游 `HotSearchCoordinator`（模组默认设置，现成构建产物，没有重建）；Rust = 本分支（含第一轮内核修复，`docs/FORK-FIXES-2026-11-30.md`）的 `sts2 solve-host`，策略由上游 `PolicyMapper` 映射。下文除标「推断」处外都是实测。

前作：`docs/RESTORED-CORPUS-2026-11-30.md`（上一轮原局对比，修复前内核、高负载）、`docs/DIVERGENCE-AUDIT-2026-11-30.md`（关键分歧步审计方法；那次的参照是 Rust 各配置里最好的，这次换成 C# 的路线）。

## 结论

- **重跑对比**（30 秒、并行度 4、单次）：两边自然搜完且都有裁判结局 56 场（上次 54），**C# 更好 28、Rust 更好 12、相同 16**（上次 26/12/16）；折算合计 C# 1977 / Rust 1794（差 183，上次差 202）。Rust 没有裁判结局的场从 10 场降到 7 场：上次「自称与裁判不符」的 `Q011-O047`、`Q012-O051` 和选择不匹配的 `Q011-O046` 现在都被采纳；`Q010-O041` 仍不按时退出（可复现）。
- **C# 路线转成 Rust 动作序列**：64 场全部转成轨迹，HotKernel 回放 64/64 与 C# 裁判一致；**Rust 内核回放 55/64 与 C# 裁判一致**（从宿主请求导入 53/53，另 2 场没有宿主请求）。不一致的 9 场全部能归因：1 场 Rust 导入不了，8 场是 **Rust 内核与原版不同**（卫队 Guards 不做事 4 场、丰饶 Abundance 不给选择、「阻止战斗结束」钩子没被看、永恒牌在战斗里不能变化、瀑布巨人不自爆），见「待并入已知问题」。
- **审计**（被审 = Rust 生产配置不限时；参照 = C# 路线；24 场有遗憾，合计 278）：**前 3 回合照 C# 走，24 场里 21 场就能追上 C#**，挽回 252/278（其中 `q001-q01` 一场 103）；k* 落在第 1 回合 10 场、第 2–3 回合 11 场、中段 3 场、末段 0。类别：同类牌取舍 3 场/120、攻防取舍 5/47、用药时机 3/41、出牌顺序 5/26、结束回合时机（C# 先收手）3/17、先铺能力 2/13、目标选择 2/12、选牌 1/2。12 场曲线明显不单调。
- **Rust 更好的 12 场**：9 场两条路线在第 1 回合就分开；C# 差在出牌取舍 8 场（Rust 多出 63）、结束回合时机 1 场（39，C# 第 1 回合什么都不出就结束回合）、用药 1 场（18）、出牌顺序 2 场（4）。两边的强项不重合：C# 赢在前 3 回合的「资源/引擎牌与收手」，Rust 赢的场 C# 多在第 1 回合出了次优的牌（推断：两边互补，取两者较好可再多 124 点）。
- **故障 1（不遵守时限）**：复现。`Q010-O041` 的 solve-host 在 45 秒被看门狗杀掉；单独重跑 174 秒仍在一个线程上跑同一个出牌动作。时间预算只在束搜索的「回合层」和「动作深度波次」之间检查（`sts2-search/src/coordinator.rs:6145`、`:6199`），波次内的单个父节点展开、以及内核执行一个动作本身都不看时限；这个动作是一条「抽牌 → 抽到即自动打出 → 再抽牌」的递归链（推断：`HellraiserPower`，`sts2-content/src/powers/batch_a_m.rs:780–816`）。
- **故障 2（自称结局与裁判不符）**：修复后的内核上，上次的 `Q011-O047`（自称 43、裁判 2）不再复现：现在 Rust 自称 43、HotKernel 回放也是 43；被采纳的 57 条 Rust 路线逐步摘要与 HotKernel 全部一致。剩下 2 场选择不匹配都是 Rust 内核错：`Q012-O054` 是「阻止战斗结束」钩子没被看（预思 Thinking Ahead 不让选牌），`Q013-O058` 是丰饶 Abundance 不给选择。

## 1. 重跑真实原局上的对比

做法同 `docs/RESTORED-CORPUS-2026-11-30.md` 第 4 节：`--versus --bundles`，每场先恢复原局再取根，C# 与 Rust 紧挨着跑、逐场交替先后，两条路线都放到 C# HotKernel 上当裁判（Rust 路线经上游 `InCombatRustKernelResultMaterializer` 回放）。Rust 二进制是本分支构建后拷到 `target/teacher-bin/` 的副本（跑的过程中重新编译不影响它）。

- 负载：开跑前 1/5/15 分钟均值 5.05 / 15.14 / 24.39，结束时 10.39 / 20.82 / 25.52（12 核；上一轮开跑前 78）。全程 264 s。
- 运行前 `pgrep -x SlayTheSpire2` 无游戏进程；`run.sh` 前后清单：存档目录 4921 项、游戏 mods 目录 503 项、CombatSolver/Sentry 用户目录 74 项，**都无差异**。上游副本 `.local/offline-harness/` 仍只有原来的 `hot-parity/`。

| 视角 | 上次（修复前、高负载） | 本次 |
|---|---|---|
| 两边自然搜完且都有裁判结局 | 54 | 56 |
| C# 更好 / Rust 更好 / 相同 | 26 / 12 / 16 | **28 / 12 / 16** |
| 胜场 C# / Rust | 53 / 52 | 55 / 53 |
| 折算终局生命合计 C# / Rust | 1956 / 1754 | **1977 / 1794** |
| 撞时间上限（不计） | `Q011-O046`（两边都撞，Rust 被拒） | `Q011-O046`（只有 C# 撞：30 050 ms；Rust 6 106 ms 自然搜完、被采纳） |
| 求解耗时中位数 C# / Rust | 1 371 / 681 ms | 592 / 306 ms |

Rust 没有裁判结局的场：

| 原因 | 上次 | 本次 |
|---|---|---|
| 没有请求（`PreserveResources` 交给 C#） | `Q008-O034`、`Q010-O042` | 同 |
| `model_unmapped`（`DEPRECATED_RELIC`） | `Q001-Q02` | 同 |
| `projection_unsupported`（`PotionAutoplayChoice: CARD.PREPARED`） | `Q009-O040` | 同 |
| 不按时退出 | `Q010-O041`（274 s 被外部看门狗杀，`process_error`） | `Q010-O041`（宿主内看门狗 45 s 杀掉，`host_timeout`） |
| 被拒 `replay_state_divergence` | `Q011-O047`、`Q012-O051` | 无 |
| 被拒 `replay_choice_mismatch` | `Q011-O046`、`Q012-O054`、`Q013-O058` | `Q012-O054`、`Q013-O058` |

逐场变化（Rust 状态或任一方折算结局变了的 7 场）：

| 场 | Rust 状态 上次 → 本次 | C# 折算 | Rust 折算 | 说明 |
|---|---|---|---|---|
| `Q011-O047` | 被拒（状态分歧）→ 采纳 | 4 → 4 | — → 43 | 见第 4.2 节 |
| `Q012-O051` | 被拒（状态分歧）→ 采纳 | 17 → 17 | — → 0（打输） | |
| `Q011-O046` | 被拒（选择不匹配）→ 采纳 | 25 → 49 | — → 45 | C# 两次都撞 30 秒上限，不计 |
| `Q010-O041` | `process_error` → `host_timeout` | 52 → 52 | — | 见第 4.1 节 |
| `Q001-Q04` | 采纳 | 12 → 12 | 18 → 6 | Rust 6 361 ms（上次 1 156 ms），推断与组合内的计时有关，没查 |
| `Q012-O055` | 采纳 | 36 → 36 | 16 → 21 | |
| `Q015-O066` | 采纳 | 41 → 41 | 34 → 38 | |

## 2. C# 路线 → Rust 动作序列

### 做法

两边的牌身份不同（HotKernel 的牌实例 vs Rust 的柄号），所以中间用一种**不含柄号的轨迹**：就是 Rust 求解响应里 `actions` 的格式（`RustKernelActionTraceDto`），牌 = 「手牌里第几张同 ID 牌」+ 升级 + 附魔，目标 = combatId，药水 = 栏位 + ID，选择 = 每次待决选择一个提示，提示里的牌按「ID + 升级」与同键次序。上游 Materializer 正是按这套规则把 Rust 路线对应到 HotKernel 上，这里只是反方向用。

1. **宿主**（`VersusRunner.ExportTeacher`）：C# 求解后，把 `SolverResult.BestNode.Actions`（`PlanAction`）逐条写成轨迹。选择的执行顺序取「动作内的主选择、嵌套选择」在前、`TurnStartChoices`（敌人回合与回合开始的选择）在后，与 `HotPlanMaterializer.BuildPlanAction` 拆分前的顺序相同。然后**用 Materializer 自己的解析在 HotKernel 上逐动作回放这条轨迹**，核对胜负、终局生命、用药与 C# 裁判一致，并记下每步的局面摘要（生命、格挡、能量、星、手牌、各牌堆张数、敌人 combatId:生命/格挡、药水栏、是否结束）。
2. **Rust**（新子命令 `sts2 teacher-convert`，`sts2-cli/src/teacher.rs`）：从根状态或宿主请求导入，逐条在当前 Rust 状态上解析出 `PlannedAction`（选择一律先以空队列执行，遇到待决选择按轨迹的提示逐个回答、记下候选下标），执行，记同形的局面摘要；最后用 `outcome::evaluate`（与 bench 同口径）从根整条回放。提示按来源（`sourceId`）对齐：Rust 没问到的有牌提示记为「Rust 未问」，空提示记为跳过，结局一致与否由回放核对兜底。
3. **验证**：Rust 回放的胜负、终局生命、用药都与 C# 裁判一致才算通过；两边逐步摘要第一处不同的那一步记为「第一处状态分歧」（战斗结束那一步只比生命与敌人，最后打出的牌两边落堆的时点不同）。

没有沿用锁步对拍器「连走」模式的映射：它对的是真游戏动作 → Rust（逐步子进程），这里的动作源是 HotKernel 的计划，进程内解析更快，也能直接给审计用。

### 结果

| | 场数 |
|---|---|
| C# 有裁判结局 | 64 |
| 轨迹在 HotKernel 上回放与 C# 裁判一致 | **64** |
| Rust 回放与 C# 裁判一致（从根状态导入） | **55** |
| Rust 回放与 C# 裁判一致（从宿主请求导入；62 场有请求） | 53（另 2 场没有请求：`Q008-O034`、`Q010-O042`，从根状态通过） |
| 通过的场里「Rust 未问」或补选的提示 | 0 |
| 通过的场里中途有状态分歧 | 0 |

不一致的 9 场（逐场原因，第 n 步从 1 数）：

| 场 | 停在 | 原因 | 归因 |
|---|---|---|---|
| `Q001-Q02` | 导入 | `unsupported Relic: DEPRECATED_RELIC`（玩家带的内容模组遗物） | 恢复环境，不是内核问题 |
| `Q003-O007`、`Q008-O033`、`Q012-O055`、`Q014-O061` | 打出卫队 Guards 那一步 | HotKernel 把选中的手牌变成 `MINION_SACRIFICE`，Rust 什么都不做（不问选择、手牌不变）；下一步要打的 `MINION_SACRIFICE` 在 Rust 手里不存在 | **Rust 内核错**：`sts2-content/src/cards/regent.rs:1046` `CardId::Guards => Ok(CardPlayOutcome::default())`；原版 `Guards.OnPlay` 从手牌任选 0..N 张变成 MinionSacrifice（升级版再升级） |
| `Q013-O058` | 打出丰饶 Abundance | HotKernel 让选 3 张升级能力牌之一（C# 选 `DEMON_FORM+1`），Rust 不问、直接给第一张（`BARRICADE+1`） | **Rust 内核错**：`sts2-content/src/cards/colorless_special.rs:620–640` 只把第 0 张加进手牌；原版 `Abundance.OnPlay` 用 `CardSelectCmd.FromChooseACardScreen` 让玩家选 |
| `Q012-O054` | 第 22 步全息影像 Hologram | 试验体（`TEST_SUBJECT_BOSS`）第一阶段刚被打死（生命 0、等复活），HotKernel 照常从弃牌堆选牌回手，Rust 不问、不回手 | **Rust 内核错**：Hologram 的 `hooks::is_ending(state)` 判断（`sts2-content/src/cards/defect.rs:1035`）不看「阻止战斗结束」钩子，见待并入已知问题 C |
| `Q013-O060` | 第 3 步冲锋 Charge | C# 从抽牌堆选了进阶之灾 `ASCENDERS_BANE`（永恒）去变化；Rust `resume_choice` 报 `Eternal cards cannot be transformed.` | **Rust 内核错**：`sts2-kernel/src/commands/card.rs:150` 等三处一律禁止变化永恒牌；原版 `CardModel.IsTransformable` 只在牌位于牌组（`PileType.Deck`）时禁止 |
| `Q006-O022` | 第 49 步（第 14 回合结束回合） | HotKernel：瀑布巨人第 12 回合「死」后进入将爆状态，第 13 回合敌人回合做 `ABOUT_TO_BLOW_MOVE`，第 14 回合 `EXPLODE_MOVE` 打 32 并自杀，战斗胜利；Rust：第 12 回合敌人回合后招式直接记成 `EXPLODE_MOVE`、蒸汽喷发 53 层一直不清，第 13、14 回合都没有爆炸，战斗不结束 | Rust 与 HotKernel 不同；原版 `WaterfallGiant` 的招式链与 HotKernel 一致。推断与 C 同源（巨人死后靠 `SteamEruptionPower.ShouldStopCombatFromEnding` 续命，Rust 的未检查判断把战斗看成「正在结束」而跳过它的招式），**没有逐步追到具体判断处** |

另：`Q012-O055` 在卫队之前第 7 步（灾厄 Catastrophe+，随机打出抽牌堆的牌）敌人生命 287 / 281 已不同，推断是随机数消耗方式不同，未归因。

产出 `corpus/restored/teacher-csharp.json`：每场 C# 结局、求解耗时与配置、`actions`（根状态上的柄号）、`hostActions`（宿主请求上的柄号；与入库的 `host-requests/` 是同一份状态，已逐字段核对 62/62 相同）、`verified` 与两种导入各自的验证细节。

## 3. 以 C# 路线为参照的关键分歧步审计

### 做法与近似

- 被审：`tools/policy-lab/policies/prod.json`（首领房 `prod-boss.json`），**不限时**（`timeBudgetMs: 0`），所以可复现；参照 = 上一节通过验证的 C# 路线。遗憾 = 参照折算终局生命 − 不限时生产配置从根求解的折算终局生命（不是 30 秒档的差）。
- 方法与 `docs/DIVERGENCE-AUDIT-2026-11-30.md` 第 2 节相同（同一个 `audit` 函数）：沿参照路线在每个回合边界定住前缀、让被审策略续解，再在「第一次达到」与「此后保持」的回合里逐动作细化。全部 27 场都做了细化（求解 348 次，墙钟 78 s，并发 4）。
- **从宿主请求审计**：先核对「从根状态求解」与「走宿主请求求解」（同一生产策略、不限时）：59 场可比里 50 场结局相同（42 场路线逐动作相同），**9 场不同**。根状态导入后幕序号一律为 0，宿主请求是 0/1/2（各 21/19/19 场）；结局不同的 9 场全是第 3 幕（`actIndex` 2）的首领或精英（`Q001-Q03`、`Q001-Q05`、`Q001-Q06`、`Q001-Q07`、`Q008-O035`、`Q011-O046`、`Q013-O056`、`Q013-O058`、`Q015-O070`；差 1–26 点）。所以审计改用 `sts2 teacher-convert --audit`：调同一个审计函数，但根从宿主请求导入（保留幕序号与地图位置），参照取 `hostActions`。27 场里 25 场从宿主请求、2 场（没有请求的 `Q008-O034`、`Q010-O042`）从根状态。审计的 9 场根状态/宿主请求不同的场里有 3 场在审计集（`Q008-O035`、`Q013-O056`、`Q015-O070`），都是从宿主请求审的。
- 选场：C# 30 秒档折算更高的 23 场（剔除 4 场 C# 路线未通过验证的、1 场 C# 撞上限的 `Q011-O046`），加 Rust 没有裁判结局而 C# 正常、根能被 Rust 导入、路线已验证的 4 场（`Q008-O034`、`Q009-O040`、`Q010-O042`，以及 `Q010-O041`——它不限时求解不会结束，见第 4.1 节，**没审**）。共 27 场；其中 3 场不限时的 Rust 已不比 C# 差（`Q008-O034` −1、`Q009-O040` −6、`Q010-O042` −6），实际有遗憾 24 场、合计 278。

### 3.1 类别

按实际分开处归（第一步与 C# 等价时取整条路线第一次分开的位置；类别是启发式规则 + 人工注记）：

| 类别 | 场数 | 遗憾合计 | 其中「第一步等价」 |
|---|---|---|---|
| 同类牌取舍（资源/引擎牌为主，见注） | 3 | **120** | 1 |
| 攻防取舍 | 5 | 47 | 1 |
| 用药时机 | 3 | 41 | 1 |
| 　其中「Rust 此时用药、C# 不用」 | 2 | 34 | 0 |
| 出牌顺序 | 5 | 26 | 1 |
| 结束回合时机（全部是 C# 先收手） | 3 | 17 | 0 |
| 先铺能力（全部是 Rust 先出能力） | 2 | 13 | 1 |
| 目标选择 | 2 | 12 | 2 |
| 选牌类决策 | 1 | 2 | 0 |

注：「同类牌取舍」的三场里两场是资源牌：`q001-q01` 的 C# 出狂乱逃脱 FranticEscape（Rust 出打击），`q010-o045` 的 C# 出燃烧契约 Burning Pact 消耗打击抽 2（Rust 出岿然不动 Impervious）。加上结束回合时机里「C# 有能量和打击却收手」（`q013-o056`）、选牌类的 True Grit 消耗 Headbutt 还是进阶之灾，**与资源/节奏有关的分歧至少 5 场、遗憾约 140**。

### 3.2 位置、短期、形状

| | 场数 / 遗憾 |
|---|---|
| k* 在第 1 回合 | 10 |
| 第 2–3 回合 | 11 |
| 中段 | 3 |
| 末段（最后两回合） | 0 |
| 按实际分开处：第 1 / 2–3 / 中段 / 末段 | 8 / 12 / 4 / 0 |
| C# 在分歧回合「短期更亏」（敌人回合后折算生命更低，或同生命而敌人剩得多） | 10 场 / 74 |
| C# 短期不亏 | 14 场 / 204 |
| `oneStep` / `multiStep` / `reachThenDrop` | 8 / 7 / 9（有遗憾的 24 场） |
| 曲线明显不单调（后面比前面某点低 5 以上） | 12 |
| 曲线最高点高于 C#（照 C# 走一段再交给 Rust，结果比 C# 还好） | 9 场（另有 2 场无遗憾的也是） |

- 「短期更亏、长期更赚」只占遗憾的 27%（74/278）；多数分歧回合里 C# 的这一回合并不吃亏。和上一轮审计（参照是 Rust 自己最好的配置）的结论一致：主要病因不是评分短视。
- 不单调说明「多照 C# 走几步」不保证更好（12 场），前缀提示要取最好的点。

### 3.3 「前 N 步照 C# 走就能追上」的 N

第一次达到 C# 的 k*（动作数）：1, 1, 1, 1, 2, 2, 3, 3, 3, 3, 4, 6, 6, 7, 7, 8, 10, 10, 15, 16, 16, 16, 28, 61（中位数 6）。按回合：第 1 回合内 8 场、第 2–3 回合 12 场、第 4–6 回合 3 场、更晚 1 场（`q015-o070`，第 8 回合）。

按「照 C# 走完前 T 个回合、之后交给 Rust」的回合边界点算（24 场、遗憾 278）：

| T | 挽回（取该边界的点） | 达到 C# 的场 | 挽回（取前 T 回合内各边界最好的点） |
|---|---|---|---|
| 1 | 62 | 10 | 86 |
| 2 | 105 | 14 | 129 |
| 3 | **252** | **21** | 252 |
| 5 | 258 | 21 | 265 |
| 整条 | 278 | 24 | 278 |

T=3 的大跳主要来自 `q001-q01`（103，第 4 回合开头才追上）；去掉它，T=3 挽回 149/175。推断：用 C# 结果给 Rust 做「前 2–3 回合的前缀提示」能挽回这批遗憾的大部分；而「Rust 沿自己路线逐回合重解」（上一轮第 6 节）只能找回「把首步定死、束不被分走」那一类，对「Rust 自己根本走不出第一步」的场（如 `q001-q01` 前 3 回合都是 −18）帮不上。

### 3.4 例子（实测）

- **`q001-q01` 故障机器人 vs `THE_INSATIABLE_BOSS`（遗憾 103）**：Rust（30 秒档与不限时都是）只找到死路（−18）。照 C# 走完前 3 回合（k=15）f 跳到 81，第 4 回合第 1 个动作 C# 出狂乱逃脱、Rust 出打击，再照这一步就 85（C# 满血胜）。曲线 −18, −18, −18, 81, 85…：问题全在前 3 回合。C# 这一场在自适应第 2 级才得到结果（`escalationStage` 2）。
- **`q010-o045` 铁甲 vs 虱群之母（遗憾 11，C# 短期更亏）**：第 1 回合第 2 个动作，C# 出燃烧契约（消耗一张打击、抽打击与防御），Rust 出岿然不动（30 格挡）。这一回合 C# 多掉 10 血（59 vs 69），但 f 从 41 跳到 64 并一直保持：典型的「先亏后赚」资源牌。
- **`q013-o056` 铁甲 vs `AEONGLASS_BOSS`（遗憾 9，C# 先收手）**：第 1 回合，C# 出完耸肩无视 Shrug It Off 就结束回合（手里还有 6 点能量和打击），Rust 再打一张打击。敌人回合后两边生命相同、Rust 多打 6 血，但 f 51 → 68。推断：多打这一张会改变后续抽牌/洗牌，C# 看得更远（没核对）。
- **`q015-o070` 故障机器人 vs `AEONGLASS_BOSS`（遗憾 27，用药）**：第 8 回合第 3 个动作，Rust 喝敏捷药水、C# 出防御+。该回合后 Rust 多 3 血但多用一瓶药（折算 50 vs 56）。与上一轮审计的「搜索多喝药」同一类：Rust 的药水代价口径与评测的每瓶 9 点不一致。
- **`q012-o051` 铁甲 vs 寄生蛙精英（遗憾 17，C# 短期更亏）**：第一步等价，整条路线在第 4 回合第 1 个动作分开：C# 用痛击 Bash 打寄生蛙，Rust 出放血 Bloodletting+。C# 这一回合折算少 41（打死它放出蠕虫），曲线追上后又掉（`reachThenDrop`，最高 26）。与上一轮「敌人分裂/召唤」的病因一致。

## 3.5 Rust 更好的 12 场：C# 差在哪

不做审计，只比两条路线（都在 HotKernel 上回放过）第一处不同的位置：

| 场 | Rust 多出 | 第一处不同（回合） | 粗分类 | C# | Rust |
|---|---|---|---|---|---|
| `Q011-O047` | 39 | 1 | 结束回合时机 | 第一个动作就结束回合 | 打击 |
| `Q001-Q07` | 18 | 2 | 用药/选择 | 许愿 Wish 选 Soul，本回合喝药 | 许愿选 Wish，不喝药 |
| `Q001-Q03` | 15 | 1 | 出牌取舍 | 侧步 Sidestep | 灵动步法 Footwork+ |
| `Q006-O022` | 13 | 2 | 出牌取舍 | 打击 | 无情 Unrelenting |
| `Q001-Q05` | 12 | 1 | 出牌取舍 | 霸凌 Bully | 恶魔之焰 Fiend Fire+ |
| `Q001-Q06` | 11 | 1 | 出牌取舍 | 凶恶 Vicious+ | 上勾拳 Uppercut |
| `Q003-O009`、`Q015-O067`、`Q006-O021`、`Q014-O061` | 4、4、2、2 | 1 | 出牌取舍 | | |
| `Q001-Q09`、`Q014-O063` | 3、1 | 1 | 出牌顺序 | | |

- 9/12 在第 1 回合分开；C# 差在出牌取舍 8 场（Rust 多出 63）、结束回合 1 场（39）、用药 1 场（18）、出牌顺序 2 场（4）。
- `Q011-O047`：C# 第 1 回合什么都不出（该回合后敌人多 6 血、生命相同），最终 C# 13 血用 1 瓶（折算 4），Rust 43 血。这是 C# 唯一的「大失手」。
- 互补：C# 强在 Rust 走不出的前 3 回合节奏（资源牌、收手、能力时机），Rust 赢的场多是 C# 第 1 回合选错一张牌（推断）。两者取较好：本次 56 场合计可到 1977 + 124 = 2101。

## 4. 两个 Rust 侧故障

### 4.1 不遵守时限（`Q010-O041`）

- **复现**：30 秒档里 `solve-host` 在 45 s 被宿主内看门狗杀掉（请求的整体超时 35 s + 10 s，`host_timeout`）。单独重跑同一请求（`target/lockstep/teacher-t30/requests/rust-prod/Q010-O041.json`）到 174 s 仍不退出（手动结束）；不限时的 `--fidelity` 求解（生产策略）同样不结束（165 s 手动结束）。同一场 C# 1.9 s 打赢剩 52；C# 的路线在 Rust 内核上回放也正常（验证通过），问题只在 Rust 搜索探到的某个分支。
- **采样**（`/usr/bin/sample`，进程运行到第 69 s 时采 6 s）：主线程停在 `run_beam_pass_with_resources` 等 rayon 作用域，其余工作线程空等，**只有一个工作线程**一直在 `execute_action_from_parent → CombatEngine::play_card_prechecked → run_card_play_loop → ironclad::on_play → card_pile::draw → hooks::dispatch_void_combat_slot → powers::batch_a_m::dispatch_hook → autoplay::from_cards → play_internal_with_prepaid → … ` 里递归。也就是**一个出牌动作执行了一分多钟还没返回**。
- **时限在哪检查**（读码）：
  - `sts2-search/src/coordinator.rs:6145`：每个回合层开始前；`:6199`：每个动作深度的波次开始前。
  - `:6448–6452`：波次内每个工作线程取父节点的循环只看 `cancel` 与 `abort`，**不看时限**；而 `cancel` 在 `solve-host` 里永远是 false（`sts2-cli/src/solve_host.rs` 不传取消，游戏内桥接超时后才置位）。
  - 内核执行一个动作（`execute_action_from_parent`，`:3715` 起）**没有任何步数或时间上限**：一张牌引起的「抽牌 → 抽牌钩子自动打出 → 再抽牌」链能无限长。推断这条链是 `HellraiserPower` 的「抽到打击就自动打出」（`sts2-content/src/powers/batch_a_m.rs:780–816`，`batch_a_m` 里唯一在抽牌钩子上调 `autoplay::from_cards` 的分支）；它只在「敌人全是无限血显示」时有 9 次上限，否则不限。这个能力从哪来（牌组 22 张与药水栏里都没有这张能力牌，推断由随机生成牌的效果带入）没追查，链是否真的无限也没判定。
  - `sts2-ffi/src/host_wire.rs:1747`：整体超时只在搜索**返回之后**比较一次，搜索不返回就永远到不了这里。
- **修复建议**：① 工作线程每取一个父节点前也检查时限（`started.elapsed() >= soft_time_budget_ms` 时置 `abort`），并给 `solve-host`/桥接一个按整体超时置位的取消令牌；② 内核给单个动作加「自动打出/连锁出牌次数」上限（超出就报 `Unsupported` 或让该分支失败），这才能打断单个动作内的长链；③ 宿主侧把求解放到子线程，整体超时到了就返回 `best_so_far`（已有字段）。只做 ① 不够，本例卡在单个动作内部。

### 4.2 自称结局与裁判不符

- **上次的 `Q011-O047`（Rust 自称 43、HotKernel 回放 2）**：修复后的内核不再复现。这次 Rust 自称 43 血胜，Materializer 回放与自己的逐动作回放都是 43，被采纳。没有回到修复前的内核逐个确认是哪一条修复起的作用（推断是第一轮修复里的某条，未区分）。`Q012-O051`（上次手牌数 3/0）同样被采纳（Rust 自称输、回放也输）。
- **逐步核对**：把每场 Rust 路线（轨迹）同时在 HotKernel（宿主写的 `hotSteps`）和 Rust（`sts2 teacher-convert` 从同一宿主请求）上走，逐步比较局面摘要：**被采纳的 57 条路线全部逐步一致**；被拒绝的 2 条在 HotKernel 停下之前也逐步一致，停在选择上：
  - `Q012-O054`（第 27 步预思 Thinking Ahead+）：HotKernel 要一次「从手牌选一张放回抽牌堆顶」，Rust 的轨迹里没有。前面第 22 步协同 Synthesis 打死了试验体第一阶段（生命 0、等复活），Rust 的预思在 `hooks::is_over_or_ending(state)`（`sts2-content/src/cards/colorless_special.rs:2738`）处提前返回、不让选。**Rust 内核错**，见待并入已知问题 C。（C# 路线在同一场同一机制下卡在全息影像，第 2 节。）
  - `Q013-O058`（第 14 步丰饶 Abundance+）：HotKernel 要选生成牌，Rust 不给选择。**Rust 内核错**，见待并入已知问题 B。
- 上次「选择不匹配 3 场、状态分歧 1 场」里的 `Q011-O046`（预思的来源牌堆 Rust 说手牌、HotKernel 说抽牌堆）这次被采纳，未再出现。

## 5. Rust 搜索该从 C# 学什么

按能挽回的差值排序（依据都是本次实测；收益上限 = 该类全部遗憾，实际只能挽回一部分）：

1. **前 3 回合要搜得更宽/更久，走不出就升级**（依据：3.3 节，照 C# 走完前 3 回合 21/24 场追上、挽回 252/278；k* 有 21 场在前 3 回合；`q001-q01` 的 Rust 只有死路、C# 在自适应第 2 级打成满血）。具体：对前 1–3 回合单独加预算（`early_turn_exploration_*`、`use_novelty_search` 在生产配置里都关着，是现成开关）；结果是 `DeathOnly` 或战损明显高于某个阈值时，像 C# 那样升级到更大的束宽/不同评估重解。上限 252。
2. **资源/引擎牌与「收手」的估值**（依据：3.1 节，同类牌取舍 120（主要是狂乱逃脱、燃烧契约）、C# 先收手 3 场/17、`q013-o056`；合计约 140）。Rust 倾向把能量花在当回合的伤害/格挡上；C# 更愿意先过牌、消耗废牌或留着不出。可以在回合评估里给「手牌/抽牌堆质量」（消耗掉的诅咒/基础牌、下回合可用的牌）记分，或在束里按「本回合打出的牌集合」分桶保留，避免「多打一张」的分支挤掉「收手」的分支。
3. **统一药水口径**（依据：用药时机 3 场/41，其中「Rust 此时用药、C# 不用」2 场/34；与上一轮审计的头号病因相同）。见 `docs/DIVERGENCE-AUDIT-2026-11-30.md` 第 8 节第 2 条。
4. **攻防取舍与出牌顺序**（依据：攻防 5 场/47、出牌顺序 5 场/26、先铺能力 2 场/13、目标选择 2 场/12）：多数是「第一步等价、后面才分开」或曲线不单调的场，推断是束内多样性问题，沿用上一轮第 8 节第 3 条（按回合首个动作/已出牌集合分桶限额）。
5. **用 C# 的结果做前缀提示**（工程上最直接）：游戏里 C# 与 Rust 本来就都在跑；把 C# 路线的前 2–3 回合当作 Rust 的一个起点（或束里的一个保留种子）。按 3.3 节，T=2 取最好挽回 129、T=3 挽回 252（本批 24 场）；反过来 Rust 更好的 12 场多在第 1 回合分开（3.5 节），两边取较好可再多 124。

## 待并入已知问题

（格式同 `docs/KNOWN-ISSUES.md`；**没有改动该文件**。官方中文名未逐个核对的已注明。）

### 卫队（官方中文名未核对） Guards（卡牌）

- **Rust 位置**：`sts2-content/src/cards/regent.rs:1046` `CardId::Guards => Ok(CardPlayOutcome::default())`
- **Rust 值**：打出后什么都不做：不问选择，手牌不变
- **原版值**：`Guards.OnPlay` 用 `CardSelectCmd.FromHand`（0..999999999 张）让玩家选手牌，每张 `CardCmd.Transform` 成 `MinionSacrifice`，升级版的 Guards 把生成的牌再升级
- **影响判断**：会改变战斗结果。C# 路线里 4 场（`Q003-O007`、`Q008-O033`、`Q012-O055`、`Q014-O061`）打了卫队，Rust 回放从那一步起手牌不同、后续动作走不通；Rust 搜索也看不到这张牌的价值
- **来源**：C# 老师路线在 Rust 内核上回放，2026-11-30；见 `docs/CSHARP-TEACHER-2026-11-30.md` 第 2 节

### 丰饶（官方中文名未核对） Abundance（卡牌）

- **Rust 位置**：`sts2-content/src/cards/colorless_special.rs:620–640`
- **Rust 值**：生成 3 张升级的能力牌，直接把第 0 张（本回合免费）加进手牌，其余两张移出；没有选择
- **原版值**：`Abundance.OnPlay` 生成 3 张、全部升级后 `CardSelectCmd.FromChooseACardScreen` 让玩家选 1 张，选中的本回合免费、加入手牌
- **影响判断**：会改变战斗结果。`Q013-O058`：C# 选 `DEMON_FORM+1`，Rust 只能拿到 `BARRICADE+1`；Rust 自己的路线也因此被 Materializer 拒绝（HotKernel 要一次 `GeneratedCard` 选择，Rust 轨迹里没有）
- **来源**：同上，第 2 节与第 4.2 节

### 战斗是否正在结束不看「阻止战斗结束」钩子 hooks::is_ending / is_over_or_ending（机制）

- **Rust 位置**：`sts2-kernel/src/hooks.rs:1533–1541`（`is_over_or_ending` / `is_ending` 只看 `has_lost`、`battleworn_dummy_timed_out`、`has_won_raw`）；`sts2-content/src` 里有 50 处调用这两个未检查版本（`grep -rn "hooks::is_ending(\|hooks::is_over_or_ending(" sts2-content/src`），如全息影像 `cards/defect.rs:1035`、预思 `cards/colorless_special.rs:2738`。同文件已有看钩子的 `is_ending_checked` / `is_over_or_ending_checked`
- **Rust 值**：主要敌人全部生命 ≤ 0 时即视为「正在结束」，即使有 `ShouldStopCombatFromEnding` 为真的能力（试验体复活 `AdaptablePower`、瀑布巨人 `SteamEruptionPower`、寄生蛙 `InfestedPower`、`SurprisePower`、`StockPower`）；这期间的选牌、后续效果被跳过
- **原版值**：`CombatManager.IsCombatEnding`（`IsEnding` 的实现）在没有活着的主要敌人时还要问 `Hook.ShouldStopCombatFromEnding`，为真则不算正在结束；`CardSelectCmd.FromCombatPile` 等按 `IsEnding` 判断
- **影响判断**：会改变战斗结果。实测：`Q012-O054`（试验体第一阶段刚死）全息影像不让选牌回手（C# 路线走不通）、预思不让选牌放回（Rust 自己的路线被 Materializer 拒绝）。推断同源但没逐步追到判断处：`Q006-O022` 瀑布巨人「死」后不执行 `ABOUT_TO_BLOW_MOVE`/`EXPLODE_MOVE`、战斗不结束（见下一条）
- **来源**：同上，第 2 节与第 4.2 节

### 永恒牌在战斗中不能被变化 card_cmd::transform（机制）

- **Rust 位置**：`sts2-kernel/src/commands/card.rs:150`、`:208`、`:257`（三个变化入口都在牌带 `ETERNAL` 时报 `Eternal cards cannot be transformed.`）
- **Rust 值**：战斗中任何牌堆里的永恒牌（如进阶之灾）都不能被变化，选中即报错
- **原版值**：`CardModel.IsTransformable`：`!IsRemovable`（带永恒）时只在牌位于牌组（`PileType.Deck`）才返回 false，战斗牌堆里的永恒牌可以变化；冲锋 Charge 的 `CardSelectCmd.FromCombatPile` 也不过滤
- **影响判断**：会改变战斗结果。`Q013-O060`：C# 用冲锋把抽牌堆里的进阶之灾变成俯冲轰炸，Rust 回放在这一步报错；Rust 搜索里这类分支全部失败
- **来源**：同上，第 2 节

### 瀑布巨人 WaterfallGiant 将爆后不爆炸（怪物，待核实）

- **Rust 位置**：`sts2-content/src/powers/batch_n_z.rs:1789–1797`（`trigger_waterfall_giant_about_to_blow`）、`sts2-content/src/monsters/act1.rs:2472–2487`（`ABOUT_TO_BLOW_MOVE` / `EXPLODE_MOVE`）、`:1362`（招式后继）
- **Rust 值**：`Q006-O022` 的 C# 路线上，巨人在第 12 回合敌人回合里死亡触发将爆（生命设为 999999999）后，招式日志直接记 `EXPLODE_MOVE`，没有执行 `ABOUT_TO_BLOW_MOVE`（蒸汽喷发 53 层一直不清），第 13、14 回合招式日志又记了 `EXPLODE_MOVE` 但没有造成伤害、巨人没死，战斗一直不结束
- **原版值**：`SteamEruptionPower.AfterDeath` → `WaterfallGiant.TriggerAboutToBlowState`：`SetMoveImmediate(AboutToBlowState, forceTransition: true)`，`ABOUT_TO_BLOW_MOVE` 必须先执行一次（记下伤害、移除蒸汽喷发），下一回合 `EXPLODE_MOVE` 攻击后自杀；HotKernel 的结算与此一致（第 14 回合打 32 后战斗胜利）
- **影响判断**：会改变战斗结果（Rust 认为战斗不会以巨人自爆结束）。归因没有追完：推断与上一条（未检查的「正在结束」判断跳过了它的回合）同源，也可能是招式后继在敌人回合中途被改写；需要逐步打印 Rust 敌人回合内的判断再定
- **来源**：同上，第 2 节

### Rust 搜索单个动作的执行没有时间/步数上限（搜索）

- **Rust 位置**：`sts2-search/src/coordinator.rs:6145`、`:6199`（只在回合层、波次之间检查时限）、`:6448–6452`（工作线程循环只看取消），`:3715` `execute_action_from_parent`；`sts2-ffi/src/host_wire.rs:1747`
- **Rust 值**：`Q010-O041` 的生产请求（30 秒预算、整体超时 35 秒）一个出牌动作执行一分多钟不返回，进程不退出；不限时求解永远不结束
- **原版值**：不是原版行为问题；游戏内桥接超时后回退 C#，但 Rust 线程继续占一个核
- **影响判断**：不改变战斗结果，影响游戏内可用性（该场永远回退 C#、后台空转）；见第 4.1 节
- **来源**：本次对比与复现，2026-11-30

## 复现

```bash
cargo build --release -p sts2-cli && dotnet build tools/lockstep-host/LockstepHost.csproj -c Release
mkdir -p target/teacher-bin && cp target/release/sts2 target/teacher-bin/sts2
tools/lockstep-host/run.sh teacher-t30 --versus --bundles $PWD/target/restore/bundles --budget-s 30 --dop 4 --configs cs,rust-prod --sts2 $PWD/target/teacher-bin/sts2 --out $PWD/target/lockstep/teacher-t30
python3 -I tools/csharp_teacher.py versus --old target/lockstep/versus-restored-t30/results.jsonl
python3 -I tools/csharp_teacher.py convert            # 写 corpus/restored/teacher-csharp.json
python3 -I tools/csharp_teacher.py rustroute          # Rust 路线逐步找第一处状态分歧
python3 -I tools/csharp_teacher.py fidelity           # 根状态 vs 宿主请求（会跳不过 Q010-O041，需要手动结束那一个进程）
python3 -I tools/csharp_teacher.py audit --refine-top 100
python3 -I tools/csharp_teacher.py curves
python3 -I tools/divergence_audit.py --work-dir target/teacher summary --group audit
python3 -I tools/csharp_teacher.py rustbetter
```

审计与转换全部不限时，结果只取决于程序版本（本分支 `tool/csharp-teacher`）。对比是墙钟 30 秒档，只跑了一遍。

## 局限与最不确定的地方

- 对比只有一遍；`Q001-Q04` 的 Rust 结果两次不同（18 → 6），30 秒档的 Rust 结果受计时影响，没量化。
- 审计的参照是 C# 30 秒档的路线，不是最优；遗憾是相对它、且被审是**不限时**的生产配置，和 30 秒档的差不完全一样（如 `q015-o070` 30 秒档差 22、不限时差 27）。
- 类别是启发式规则 + 人工注记；「资源牌」没有自动判别。
- `Q006-O022` 的瀑布巨人与 `Q010-O041` 的长链都只定位到模块，没追到具体判断/具体卡牌来源，结论标了推断。
- `Q011-O047` 不再复现，但没有在修复前的内核上逐条确认是哪条修复起的作用。
- 4 场 C# 路线因卫队、1 场因永恒牌、1 场因丰饶、1 场因「阻止战斗结束」、1 场因瀑布巨人没有通过验证，没进审计；它们恰是 C# 用了 Rust 内核做不出的动作，Rust 在这些场的差距有一部分是内核问题而不是搜索问题。
