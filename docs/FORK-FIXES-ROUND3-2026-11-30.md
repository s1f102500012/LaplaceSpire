# 分叉后第三轮修复：C# 老师路线暴露的内核问题与搜索时限（2026-11-30）

分支 `fork/round3`，起点 `fc8082f`。范围是 `docs/KNOWN-ISSUES.md` 第二轮之后「未修复」的 7 条，其中 6 条来自 `docs/CSHARP-TEACHER-2026-11-30.md`（C# 路线在 Rust 内核上回放 55/64 一致，不一致的场暴露的问题）。7 条全部修完，每条一个提交；另有一个清单提交（`c094bac`）和本文档。

做法与前两轮相同：先读 `.local/decompiled/` 里的原版源码，写一条修复前会失败的测试，再做最小修改；随后跑 workspace 测试、锁步对拍、C# 老师路线回放、三份语料两套配置的批跑对比。

标注约定：「实测」是本轮运行的输出；「读码」是读两边源码确认的；「推断」是没有验证的判断。

## 汇总

| # | 条目 | 提交 | 原版依据 | 新增测试 | 对拍（fight 50 / step 20 有差异的步） | 老师路线回放一致 | 语料变化的根 |
|---|---|---|---|---|---|---|---|
| 1 | 卫队 Guards | `c117d51` | `Guards.OnPlay`、`CardSelectCmd.FromHand`、`CardCmd.Transform` | 1 | 216 / — | 55 → **58** | 5（4 根牌组有卫队 + q011-o046） |
| 2 | 丰饶 Abundance | `81955cb` | `Abundance.OnPlay`、`CardSelectCmd.FromChooseACardScreen` | 1（另改 1 条旧测试） | 216 / 17 | 58 → **59** | 1（q013-o058） |
| 3 | 「正在结束」不看阻止结束钩子 | `6c6174d` | `CombatManager.IsCombatEnding`、`Hook.ShouldStopCombatFromEnding` | 1（另改 4 处旧测试调用） | 216 / 17 | 59 → **60** | 3（试验体首领 3 根） |
| 4 | 永恒牌在战斗中可以变化 | `cfdca8c` | `CardModel.IsTransformable`、`CardCmd.Transform`、`Compact.OnPlay` | 1 | 216 / — | 60 → **61** | 4（牌组有进阶之灾） |
| 5 | 瀑布巨人将爆后不爆炸 | `887729b` | `MoveState.PerformMove`、`MonsterModel.SetMoveImmediate`、`MonsterMoveStateMachine.FindNextMoveState` | 1 | 216 / — | 61 → **62** | 1（q006-o022） |
| 6 | 循环里逐张自动出牌遇到嵌套选择 | `ddb5a64` | `ChoChorus / BeatDown / Catastrophe / TheFool.OnPlay`、`CardCmd.AutoPlay` | 1 | 216 / 17 | 62 → **63** | 2（q012-o055、q011-o046） |
| 7 | 单个动作无上限 / 搜索不守时限 | `7b62ca4` | `Pillage.OnPlay`、`HellraiserPower.AfterCardDrawnEarly`、`CardPileCmd.DrawInternal` | 1 | 216 / 17 | 63 | 0 |

「—」表示这一条之后没有单独跑 step 20 场（每两三条跑一次）。实质发散在所有运行里都是 0。「语料变化的根」按三份语料两套配置合并计根数（逐条明细见下文）；restored-prod 的 `q001-q04` 在第 2–6 条的回归里反复出现节点数小变，查明是生产配置并行度 4 下的不确定性（同一二进制重复运行也变），不计入，见「新发现的问题」。

## 逐条

### 1. 卫队 Guards（`c117d51`）

- **原版（读码）**：`FromHand(0..999999999)` 任选手牌，逐张 `CreateCard<MinionSacrifice>`、升级版先 `CardCmd.Upgrade`，再单张 `await CardCmd.Transform`（不是批量变化）。
- **内核**：原来 `on_play` 是空实现。改为 `select_from_hand(0, 手牌数)` + 续行步 1，逐张 `transform_with_upgrade` 原位替换。
- **测试**：选 2 张 / 升级版 / 一张都不选。
- **语料**：变化的根都是牌组里有卫队的 4 个 Regent 根；community q011-o046 牌组没有卫队、节点数变了、成绩不变（推断：随机生成牌生成了卫队，与第二轮对同一根的归因同类）。restored-prod 的 q014-o061 由胜 1 变成负 −18：多了卫队的分支后，15 万节点上限内没有再找到原来的路线（推断，搜索预算问题，不是结算问题；束宽 60 下同根不变）。

### 2. 丰饶 Abundance（`81955cb`）

- **原版（读码）**：3 张不同能力牌全部升级后 `FromChooseACardScreen`（`canSkip` 默认 false）选 1 张，选中的本回合免费、进手牌。
- **内核**：照发现 Discovery 的做法（候选不进牌堆、借用同一个候选标记、新续行步），min 1、不可跳过；只有 1 张候选时直接给。不再写抓取器自造的 `Abundance._generatedCandidates`。
- **与清单的出入**：无。

### 3. 「正在结束」判断（`6c6174d`）

- **原版（读码）**：`IsCombatEnding` 在没有活着的主要敌人时还要问 `Hook.ShouldStopCombatFromEnding`；`IsOverOrEnding` 建立在它之上，`FromHand`、`FromCombatPile`、`AutoPlay`、`Draw` 等都用它。
- **内核**：content 与内核命令里 56 处未检查调用全部换成 `_checked`。为此给几处只拿 `&BattleState`、没有 content 的函数补参数：内核 `card::afflict`（返回值改 `Result<bool>`）、`orb::add_slots / remove_slots`、`gold::lose_energy / lose_stars`、`card_select::from_hand_for_discard`；content 里各角色的 `select_from_hand` 等辅助函数、三个药水候选函数。未检查版本只剩搜索侧 `por.rs` 在用，加注释并记为新条目。
- **测试**：主要敌人生命 0、带 `AdaptablePower` 时全息影像照常把弃牌堆的牌拿回手；没有该能力时不拿。
- **效果**：老师路线 Q012-O054 通过；Q006-O022（瀑布巨人）**没有**因此修好，说明清单里「推断同源」不成立，见第 5 条。

### 4. 永恒牌变化（`cfdca8c`）

- **原版（读码）**：`IsTransformable = IsRemovable || Pile.Type != Deck`，`IsRemovable` 看全部关键词。`CardCmd.Transform` 只在 `!IsTransformable` 时抛错。
- **内核**：新增 `card::is_transformable`，三个变化入口改用它。
- **与清单的出入**：清单只写了变化入口。读码另发现压缩 Compact 原版按 `IsTransformable` 过滤手牌里的状态牌（手牌里恒为 true），Rust 却额外排除了永恒状态牌，一并改正。

### 5. 瀑布巨人（`887729b`）——核实结论

- **是内核与原版的行为差异，但不是清单推断的原因**。在 Q006-O022 的 C# 路线回放里逐步打印怪物状态（临时调试，未提交），实测：
  - 第 12 回合敌人回合，巨人生命 2，在自己的踩踏 STOMP_MOVE 里被反伤打死；
  - `SteamEruptionPower.AfterDeath → TriggerAboutToBlowState` 把招式强制换成 ABOUT_TO_BLOW_MOVE（`MustPerformOnceBeforeTransitioning`，执行前不能离开）；
  - act1 的招式收尾无条件把 `next_move_can_transition_away` 置 true，回合末掷招式直接跳到 EXPLODE_MOVE；
  - `_steamEruptionDamage` 从未记下，爆炸 0 伤害；自杀后蒸汽喷发还在，又触发将爆、生命重设 999999999，战斗永不结束。
- **原版（读码）**：`MoveState.PerformMove` 只给刚执行的那个招式置 `_performedAtLeastOnce`，被强制换入的状态没执行过，`CanTransitionAway` 为 false，`FindNextMoveState` 不转移。
- **内核**：act1 招式收尾只在当前状态仍是刚执行的招式时才置可离开。act2 / act3 的招式收尾是同样的写法，**没改**（没核对有没有受影响的怪物），记为新条目。
- **测试**：荆棘反伤在踩踏中打死巨人 → 下一招是 ABOUT_TO_BLOW，执行后移除蒸汽喷发、下一招才是 EXPLODE。

### 6. 循环里逐张自动出牌（`ddb5a64`）——构造的实例

清单原是读码推断、没有实例。本轮构造（单元测试，修复前实测）：

| 牌 | 局面 | 修复前（实测） |
|---|---|---|
| 灾厄 Catastrophe | 抽牌堆两张头槌 Headbutt（每张都要从弃牌堆选一张放回抽牌堆顶） | 只问一次选择（第二张覆盖了第一张的待选项），一张头槌卡在结算牌堆没落堆 |
| 愚者 TheFool | 手牌两张头槌 | 只问一次 |
| 痛打 BeatDown | 弃牌堆两张头槌 | 只问一次 |
| 合唱 ChoChorus | 手牌两张奇之咏 KiChant（每张都要从抽牌堆顶 3 张里选 1） | 第一张停在选择上后 break，第二张留在手里没打 |

- **原版（读码）**：四张牌都是逐张 `await CardCmd.AutoPlay`；ChoChorus、BeatDown 的名单开头就定好，Catastrophe、TheFool 每次在上一张（含其中的选择）结算完才从牌堆随机取下一张。
- **内核**：
  - ChoChorus：照显灵，一次交给 `from_cards`。
  - BeatDown：逐张逻辑不变；停在选择上时把已选定的剩余牌插一帧 AutoPlayResume。续打的牌目标在打出时随机取，与原版「先取目标再 AutoPlay」只在剩余某张被 ShouldPlay 拦下时随机数次序不同（记为新条目）。
  - Catastrophe、TheFool：下一张要等上一张结算完才能选，AutoPlayResume 装不下。内核新增续行：`CardPlayOutcome::resume_after_nested_step`；engine 在内层留下待选项时，用它代替 u8::MAX 作为外层出牌帧的续行步；`unwind_outer_frames` 处理非 u8::MAX 的出牌帧（调 `card_on_play_resume_after_select` 续行，做完再按 u8::MAX 收尾）。两张牌把剩余次数编码在续行步里。
- **效果**：老师路线 Q012-O055 通过（第 7 步灾厄+ 的敌人生命 287/281 分歧消失；CSHARP-TEACHER 文档推断的「随机数消耗方式不同」实为本条）。

### 7. 单个动作无上限 / 搜索不守时限（`7b62ca4`）

**(a) 原版对这条连锁的处理（读码 + 实测状态）**。给内核加上限后在命中处打印状态（临时调试，未提交），`q010-o041` 卡住的分支是：

- 手里打出掠夺 Pillage：`Pillage.OnPlay` 用 do/while 一直 `CardPileCmd.Draw`，直到抽到非攻击牌或手牌满；
- 玩家身上有地狱召唤者之力 HellraiserPower（由随机生成牌带入，推断）：`AfterCardDrawnEarly` 把抽到的打击立刻 `CardCmd.AutoPlay`，牌离手进弃牌堆，手牌永远不满；
- 这个分支里玩家已打了一千多张牌，TenderPower 每张牌减力量与敏捷，力量 −1064，攻击 0 伤害，敌人（2 血）不死；
- 抽牌堆空了就 `ShuffleIfNecessary` 把弃牌堆洗回，同一批打击循环。

原版 `CardPileCmd.DrawInternal`、`Pillage.OnPlay`、`CardCmd.AutoPlay` 都没有次数上限或循环检测；Hellraiser 只对「敌人全是无限血显示」限每回合 9 次。所以**这条连锁在原版里同样不会终止**，内核行为与原版一致，不是规则错误，没有「按原版修」的部分。

**(b) 内核与搜索的保险**：

- **内核**（`engine::action_chain`）：按线程计数单个动作内的自动出牌次数，每个对外入口（`start_combat`、`play_card`、`play_card_prechecked`、`use_potion`、`end_player_turn`、`resume_choice`）清零；超过 `MAX_AUTOPLAYS_PER_ACTION = 1000` 返回 InvalidAction（`KernelError::action_chain_limit`，信息写明次数与最后一张牌）。搜索对 InvalidAction 只丢弃该分支，不中止整次求解。计数放在线程局部，不进 `BattleState`，不影响打包与哈希。
- **上限取值依据（实测）**：把上限临时压到 100 重跑三份语料两套配置（192 根、两份 bench 配置都不限时），结果与 1000 时逐字相同：语料里搜索探到的所有分支，单个动作的自动出牌都不到 100 次。正常连锁受手牌上限 10 与整副牌数十张约束；1000 次只有洗牌循环才能达到，而失控的连锁 1000 次在毫秒级内截断。
- **搜索**：`run_beam_pass_with_resources_inner` 在 `soft_time_budget_ms > 0` 时起一个时限看门狗线程，到点置 `time_up`；`expand_wave_tasks` 里 11 处工作线程检查点与 `cancel` 一起看它，到点不再展开剩余父节点，主循环随后照旧以 TimeLimit 结束。不限时（bench 默认）不起线程。宿主侧的整体超时没改（搜索现在会按时返回）。

**`q010-o041` 前后（实测，每次都加外部 60 秒强杀并记最大内存）**：

| 运行 | 修复前 | 修复后 |
|---|---|---|
| 生产请求（30 秒预算、整体 35 秒） | 53 秒时仍不返回，内存 2.1 GB，被强杀 | 2.1 秒 Succeeded，展开 354984 节点，内存 254 MB |
| 同上，但用环境变量把上限放到 10 亿（只剩看门狗） | — | 60 秒被强杀：看门狗管不到单个动作内部，两层都需要 |
| 同上，上限 30 万、预算改 3 秒 | — | 3.00 秒返回（看门狗生效） |
| 不限时生产配置 bench | 不结束 | 2.3 秒，胜、终局 48 |
| 束宽 60 bench | — | 0.02 秒，胜、终局 17（这套配置探不到那条分支） |

（上限环境变量与调试打印只在临时构建 `target/fork3/cap100/sts2` 里，已从源码删掉。）

## 对拍前后（实测，种子 4026，`--max-turns 30`，均经 `run.sh`）

| 模式 | 指标 | 基线 `fork3-base-*` | 终态 `fork3-g7-chain-*` |
|---|---|---|---|
| fight 50 场 | 全程实质一致 | 50 / 50 | 50 / 50 |
| | 实质发散 / 胜负不一致 | 0 / 0 | 0 / 0 |
| | 有差异的步 / 记账 / 未分层 | 216 / 168 / 74 | 216 / 168 / 74 |
| step 20 场 | 有差异的步 / 实质 / 记账 / 未分层 | 17 / 0 / 13 / 4 | 17 / 0 / 13 / 4 |

7 次 fight 50 场、4 次 step 20 场全部与基线相同。这 7 条涉及的牌与怪物在对拍的 50 场随机阵容里没有出现到会改变状态的程度。

## C# 老师路线回放（实测）

`tools/csharp_teacher.py convert`，轨迹取 `--versus` 原跑的 `teacher/*.json`（本工作副本没有，从同仓库另一个工作副本只读拷到 `target/fork3/teacher-t30/`），输出写 `target/fork3/<条目>/teacher-replay.json`，入库的 `corpus/restored/teacher-csharp.json` 未改。

| | 基线 | 终态 |
|---|---|---|
| Rust 回放与 C# 裁判一致（根状态） | 55 / 64 | **63 / 64** |
| 同上（宿主请求；62 场有请求） | 53 | **61** |

只增不减，逐条见汇总表。仍不一致的 1 场：`Q001-Q02`，玩家带内容模组遗物 `DEPRECATED_RELIC`，Rust 导入不了（恢复环境问题，不是内核问题）。

## 语料前后（实测，`--nodes 2000000 --dop 4` / 生产配置）

两套配置：默认束宽 60（`--beam 60 --nodes 2000000`）；生产（`prod.json --nodes 150000`，首领根用 `prod-boss.json`，按 `tools/divergence_audit.py` 的分法）。恢复语料的批跑排除了 `q010-o041`（基线下生产配置不会结束），该根单列。

| 语料 / 配置 | 变化的根（基线 → 终态） | 胜/负/错误 | 折算终局生命合计 | 改善 / 退化 |
|---|---|---|---|---|
| 社区 64 / 束宽 60 | 10 | 54/10/0 → **56/8/0** | 1566 → **1611** | 4 / 1 |
| 社区 64 / 生产 | 11 | 64/0/0 → 64/0/0 | 2238 → **2264** | 2 / 1 |
| 恢复 63 / 束宽 60 | 9 | 45/17/1 → **46/16/1** | 1135 → **1201** | 4 / 1 |
| 恢复 63 / 生产 | 11 | 58/4/1 → 57/5/1 | 1919 → 1913 | 4 / 3 |
| 合成 3 / 两套 | 0 | 2/1/0 不变 | 104 / 109 不变 | — |
| `q010-o041` 束宽 60 / 生产 | — | 基线生产不结束 → 胜 / 胜 | 17 / 48 | — |

变化的根按条目（三份语料两套配置合并，都能归到对应条目）：第 1 条 4 根（卫队）+ q011-o046；第 2 条 q013-o058；第 3 条 q001-q05、q011-o046、q012-o054（试验体首领）；第 4 条 q001-q07、q011-o049、q012-o055、q013-o060（牌组有进阶之灾）；第 5 条 q006-o022；第 6 条 q012-o055、q011-o046；第 7 条 0。q011-o046 的牌组里没有卫队、灾厄等牌，三次变化都只是节点数变、成绩不变，推断是随机生成牌（牌组有光谱转换+）生成了这些牌，没有逐个分支核实。

恢复语料生产配置的退化主要是 q014-o061（胜 1 → 负 −18，第 1 条）与 q013-o060（6 → 1，第 4 条）：都是多出了原来不可行的分支后，15 万节点上限内搜到的路线变差（推断）。

## 真实原局上的 `--versus`（实测，恢复模式，30 秒档，并行度 4，只跑一遍）

`tools/lockstep-host/run.sh fork3-versus-t30 --versus --bundles <对局包> --budget-s 30 --dop 4 --configs cs,rust-prod`，Rust 用终态二进制。对局包用同仓库另一个工作副本已解开的 `target/restore/bundles`（只读）。宿主 DLL 先按 README 重新 `dotnet build`。全程 150 秒。

| 视角 | CSHARP-TEACHER 第 1 节（第一轮修复后的内核） | 本次（第三轮终态） |
|---|---|---|
| 两边自然搜完且都有裁判结局 | 56 | **60** |
| C# 更好 / Rust 更好 / 相同 | 28 / 12 / 16 | **29 / 13 / 18** |
| 胜场 C# / Rust | 55 / 53 | 59 / 56 |
| 折算终局生命合计 C# / Rust | 1977 / 1794 | 2068 / 1892 |
| 撞时间上限（不计） | `Q011-O046`（C#） | `Q011-O046`（C#） |
| Rust 没有裁判结局 | 7 场 | **3 场** |

- Rust 没有裁判结局的 3 场：`Q008-O034`、`Q010-O042` 没有请求（`PreserveResources` 按设计交给 C#），`Q001-Q02` 遗物 `DEPRECATED_RELIC` 映射不了。
- 由无结局变为有结局的 4 场：`Q010-O041`（原 `host_timeout`，现 2.5 秒、Rust 48 / C# 52）、`Q012-O054`、`Q013-O058`（原选择不匹配，第 3、2 条修复）、`Q009-O040`（原 `projection_unsupported`，第二轮 `08d89cd` 蒸馏混沌已修，那份报告跑在第二轮之前）。
- 同场对比场数从 56 变 60，两次的合计不能直接相减；新加入的 4 场里 C# 好 2（Q010-O041 52 对 48、Q013-O058 −5 对 −9）、相同 2（Q009-O040、Q012-O054）。
- 存档目录、mods、CombatSolver/Sentry 目录 `run.sh` 前后无差异；上游副本 `.local/` 下文件清单前后相同（135 个文件）。

## 测试与构建

- **workspace 测试**（`cargo test --workspace --release -- --skip throughput`）：基线 **333** 条全过 → 终态 **340** 条全过（新增 7 条）。任务说明里的「324」是第二轮收尾时的数；之后主线合并带来 `sts2-cli` 9 条（50 → 59），所以本轮基线是 333。
- **`cargo build --workspace` 警告**：7 条，与基线相同。
- **`tools/policy-lab`**：`--offline --release`，目标目录 `target/fork3/pl-target`，编译通过。
- **`tools/transpile-pilot/harness`**：按 README 第 1、2、3、6 步重新提取与生成后编译通过；行为对拍 `--seeds 40`：86 张全部一致，20640 个用例、43356 次状态比较，两边都报错的仍是 Blaze、DemonicShield，Feed 的 raw-neq 仍是 93，输出与第二轮逐字相同，**没有因本轮修复出现分歧**。
- **存档目录**：本轮全部对拍与 `--versus`（`target/lockstep/fork3-*`）`run.sh` 前后比对均无差异；每次运行前 `pgrep -x SlayTheSpire2` 都没有游戏进程。

## 新发现的问题（已追加到 KNOWN-ISSUES）

1. **act2 / act3 怪物招式收尾同样无条件置可离开**（读码推断，未构造实例）：第 5 条只改了 act1。
2. **搜索侧部分序约简仍用未检查的「正在结束」判断**（`por.rs`）：规则侧已全部改为检查版本。
3. **生产配置并行度 4 下批跑节点数不完全可复现**（实测）：`q001-q04` 用 `prod-boss.json --dop 4` 同一二进制重复运行，节点数在 324936 / 324939 / 324942 之间变化，动作相同。它让本轮第 2–6 条的 restored-prod `--exact` 回归各多出一处与改动无关的差异。
4. **痛打 BeatDown 停在选择上后续打的牌的随机目标次序**：第 6 条的已知近似。

## 最不确定的地方

- **第 7 条的上限**：取值有「压到 100 语料不变」的依据，但语料只覆盖 192 个根上搜索探到的分支；更长的合法连锁（例如大量生成牌后反复洗牌的组合）理论上存在，被截断时该分支会被丢弃。
- **看门狗的效果**只在「放大上限、3 秒预算」的构造下实测到按时返回；没有专门构造「单个波次远超时限、但没有单动作长链」的根做前后对比。
- **q011-o046 的三次变化**与第二轮一样只推断为随机生成牌所致，没有逐分支核实。
- **第 3 条改了内核几个公开函数的签名**（`afflict` 等），外部调用者（如转译小样）这次都编过了，但改动面比其他条目大。

## 结果目录

- 批跑、测试、老师路线回放：`target/fork3/<条目>/`（`base`、`g1-guards` … `g7-chain`），每条含两套配置三份语料的结果与 `cmp-*.txt`、`test-workspace.txt`、`warnings.txt`、`teacher-replay.json`、当时的 `sts2` 二进制；上限 100 的对照批跑在 `target/fork3/cap100/`。
- 对拍：`target/lockstep/fork3-*`；求解器对比：`target/lockstep/fork3-versus-t30`，汇总 `target/fork3/versus-summary.json`。
- `q010-o041` 的前后响应与采样：`target/fork3/q041-*`。
- 转译对拍：`target/fork3/transpile-m3.{txt,json}`。
- 脚本：`target/fork3/{reg,bench,lock,teacher,memwait}.sh`、`merge.py`、`diffroots.py`。
