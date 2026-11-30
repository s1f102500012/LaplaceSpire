# 分叉后第二轮修复：自动出牌选择、伤害结果、状态导出（2026-11-30）

分支 `fork/round2`，起点 `6f4068b`（第一轮修复与主线合并之后）。三组共 11 条，每条一个提交；另有一个清单提交（`ebc2ac1`）和本文档。逐条做法与第一轮相同：先读 `.local/decompiled/` 里的原版源码，写一条修复前会失败的测试，再做最小修改；随后跑 workspace 测试、锁步对拍、语料批跑对比。

标注约定：「实测」是本轮运行的输出；「读码」是读两边源码确认的；「推断」是没有验证的判断。

**中途重启**：机器在 19:42 左右内存耗尽重启。C 组第 4 条（待选项防呆）的代码已写好、命令行测试已过，但回归没跑完。重启后核对改动完整，**重跑了这一条的全部回归**，并在重启后完成：求解器对比、policy-lab 与转译小样的构建、转译对拍、导出验收终态、清单与本文档。其余各条的回归数字都是重启前得到的（结果目录完整保留）。重启后的重型运行逐个串行，每次先看空闲内存、加墙钟上限。

## 汇总

| # | 条目 | 提交 | 原版依据 | 新增测试 | 对拍（fight 50 / step 20 有差异的步） | 语料变化的根（b60 / ad90） |
|---|---|---|---|---|---|---|
| A1 | 显灵 Eidolon 自动出牌遇到选择 | `ac9592c` | `Eidolon.OnPlay`、`CardCmd.AutoPlay` | 1 | 589 / —（不变） | 0 / 0 |
| A2 | 抉择 DecisionsDecisions 自动出牌遇到选择 | `2d71fb0` | `DecisionsDecisions.OnPlay`、`CardCmd.AutoPlay` | 1 | 589 / —（不变） | 0 / 1 |
| A3 | 蒸馏混沌 DistilledChaos 自动出牌遇到选择 | `08d89cd` | `DistilledChaos.OnUse`、`CardPileCmd.AutoPlayFromDrawPile` | 1（另改写 2 条旧预期） | 589 / 69（不变） | 0 / 0 |
| B1 | 伤害结果与结算后钩子的顺序 | `7817b40` | `CreatureCmd.Damage`、`DamageResults.AllResults` | 1 | 589 / —（不变） | 0 / 0 |
| B2 | 宠物承伤的 blockRedirect | `318d9c2` | `CreatureCmd.GetDamageResults` / `ApplyDamageResults` | 1 | 589 / 69（不变） | 0 / 0 |
| B3 | 虱群之母 Curled 标志 | `67271f3` | `CurlUpPower.AfterCardPlayed`、`LouseProgenitor` 三个招式 | 1 | **579 / 65** | 1 / 1 |
| B4 | 命令行愚者基础箭位 | `95c3c90` | `PlayerCombatState` 构造、`GainArrow` | 1 | 579 / —（不变） | 0 / 0 |
| C1 | 导出补幕序号、坐标、三个计数 | `b9b0b7b` | （快照格式） | 2 | 579 / 65（不变） | 0 / 0 |
| C2 | 不再产生空 CardExtension | `9d75f15` | （快照/搜索编码） | 1 | 579 / 65（不变） | **32 / 34** |
| C3 | 出牌序号改按整场编号 | `148ab14` | `MelodyCmd.IsFirstPlayThisTurn`、`UnmovablePower`、抓取器编号 | 1 | **216 / 17** | 0 / 1 |
| C4 | 开局待选项的导出防呆 | `e834eb4` | （快照格式） | 1 | 216 / 17（不变） | 0 / 0 |

「—」表示这一条之后没有单独跑 step 20 场（按约定每两三条跑一次）。实质发散在所有运行里都是 0。

## A 组：自动出牌 / 自动用药遇到选择

**原版语义（读码）**：
- `CardCmd.AutoPlay(choiceContext, card, target)` 把同一个 `choiceContext` 交给 `card.OnPlayWrapper`。
- 被打出的牌里的 `CardSelectCmd.FromHand` 等照常弹出选择，由玩家选，没有「自动出牌时随机选」或「跳过」的分支。
- 药水的 `CardPileCmd.AutoPlayFromDrawPile` 同理；药水的 `OnUse` 要等这些牌全部打完才返回，之后才有 `AfterPotionUsed`。
- 三个来源（从消耗堆、重复打出、从抽牌堆）在这一点上没有区别。

**内核实现**：内核已有承载嵌套选择的机制。
- `autoplay::play_cards_core` 停在选择上时，把剩下的牌记进 `AutoPlayResume` 帧。
- 外层出牌流程发现 `state.pending` 已被内层设置，就补一帧 `CardPlayResume { on_play_resume_step: u8::MAX }`。
- 搜索把待选项当作选择分支展开。

三处抛出点各自的处理：
- **显灵（A1）**：原来逐张调用、遇到选择就报错。改为一次把全部候选交给 `from_cards`。
- **抉择（A2）**：改为一次交给 `from_cards(&[选中牌 ×3])`。顺带去掉了原循环里「目标为任一/随机敌人且没有可打的敌人就 break」的提前退出：原版没有这一条，没有目标时 `CardCmd.AutoPlay` 自己把牌移到结算牌堆。
- **蒸馏混沌（A3）**：药水没有「内层留下待选项」的路径，所以要动内核。
  - `potion::use_internal` 在 `OnUse` 返回、但 `state.pending` 已被设置时，补一帧 `PotionUseResume { resume_step: u8::MAX }`。
  - `engine::unwind_outer_frames` 处理这一帧：调 `finish_potion_use`（深度计数归位、`AfterPotionUsed`、空手牌检查）。

两条以旧行为为预期的既有测试改写为检验新行为：
- `sts2-ffi` 的 ffi_smoke：宿主求解从 `CapabilityMiss/projection_unsupported` 变为 `Succeeded`。
- `sts2-search` 的 integration_tests：原「Unsupported 向外传播而不剪枝」用的正是这个触发点，现改为检验搜索能展开它并取胜。

**向外传播这条代码路径因此暂无测试触发**：剩下的 `CardHookChoice`（爆击 Bombardment 自动打出自己）实际不会出现选择，构造不出来。

**前后结果（实测）**：

| 项目 | 修复前 | 修复后 |
|---|---|---|
| `q011-o046` 自适应束宽 90 | 求解失败 `unsupported CardAutoplayChoice: CARD.GLIMMER` | 胜、掉血 0、折算终局生命 49 |
| `--versus` 的 `sweep_007` | `projection_unsupported`（`PotionAutoplayChoice: CARD.PHOTON_CUT`） | `ok`，裁判判胜 |
| `--versus` 的 `synergy_037` | `projection_unsupported`（`PotionAutoplayChoice: CARD.SURVIVOR`） | `ok`，裁判判胜 |

q011-o046 的触发来源：牌组里没有抉择，牌组有光谱转换 SpectrumShift+。显灵的提交没改变这一根、抉择的提交修好了它，可知搜索中随机生成了抉择（推断，依据是两次提交的前后对比）。

## B 组

- **B1 结算后钩子的顺序（读码）**：原版 `results.AddRange(damageResults.AllResults())`，结算后钩子与返回值都按 原目标、blockRedirect、preBlockRedirect、unblockedRedirect 的顺序。
  - 改为照这个顺序压入。伤害记录的写出顺序与第一轮 88932ab 相同，所以搜索打包不变，语料 0 变化。
  - 按位置取首条结果的两处（Omnislice、愚者射击）原版都取 `FirstOrDefault`，现在取到的是原目标。
- **B2 blockRedirect（读码）**：只在伤害直接打到宠物、承伤者就是宠物时才有。
  - 实测这批对拍与语料里一次都没出现：怪物选目标时排除宠物，所以对拍与语料都 0 变化。只有单元测试覆盖。
  - 原版的两个细节照抄：
    - `IntendedHpLoss` 取的是原条目的溢出伤害（变量 `num` 已被改写）；
    - `OriginalTarget` 等于主人，因为构造函数里设的是承伤者，后面没有再改。
- **B3 Curled（读码 + 实测）**：全反编译源码里只有 `WebMove`、`PounceMove` 开头的展开动画读它，确实不影响数值。
  - 仍照原版补齐，并按抓取器的写法记在 setupFields。
  - 对拍里两类 `_curled` 差异消失：fight 50 场 589 → 579，step 20 场 69 → 65。
  - 语料只有 `q010-o045`（敌人就是虱群之母）变化，胜负与折算终局生命都不变。
- **B4 愚者箭位**：只改命令行。语料里没有愚者，0 变化。

## C 组

### C1 导出格式补字段

- **加的字段**：`LiveStateJson` 新增 6 个可选字段 `actIndex`、`mapCol`、`mapRow`、`nextCardHandle`、`nextPowerHandle`、`nextAttackId`，Rust 导出时总是写。
- **导入规则**：
  - 幕与坐标：有就用，没有为 0；
  - 牌柄、能力柄计数：取给定值与按现存对象重算值中较大的一个；
  - 攻击编号：有就用，没有从 1 起。
- **兼容性**：
  - 字段用 `#[serde(default)]`，空值不写。
  - 旧状态文件与上游 C# 抓取的状态（不带这些字段）行为与原来相同，单元测试用删掉这 6 个键的文件验证。
  - 宿主元数据仍由 host_wire / solve-host / step-host 在导入后写入并覆盖。
- **命令行**：
  - `canonical.rs` 规范化时去掉这 6 个键，否则每步都会多出只有 Rust 一边才有的差异。
  - step-host 请求里给了 `actIndex` 等就覆盖，没给就沿用状态自带的值。
  - step-host 的覆盖逻辑仍然需要（抓取的状态没有这些字段），没有可删的绕行代码。

### C2 空扩展

- **做法**：选「不产生」。`card::upgrade` 只在牌已有扩展时才去夹紧局部费用修正，没有扩展就没有修正可夹。
- **为什么不选「导入时保留」**：那样会让 Rust 自产的状态与真游戏抓取的状态编码不同。
- **附带效果**：「不产生」同时去掉了战斗中途升级产生的空扩展，例如 Armaments+、Stoke+ 生成的升级牌。

**验收（实测，`target/fork2/accept.sh`）**：全部语料都做了「`sts2 new` 导出根状态再 bench」与「直接对场景 bench」的 `--exact` 比较。两套配置下，社区 62 根与合成 3 根都逐字相同。

两套配置不一致的根数变化（社区语料）：

| 时点 | 不一致的根 |
|---|---|
| 修复前 | 35 / 34 |
| C1 后 | 32 / 31 |
| C2 后 | 只剩开局停在待选项上的 2 根 |
| C4 后 | 这 2 根 `new` 直接报错，不再产生根状态 |

**变化的根数与成绩（实测，与上一条比）**：

| 配置 | 变化的根 | 其中带空扩展的根 | 其余（战斗中途升级） | 胜/负/错误 | 折算终局生命合计 | 改善 / 退化 |
|---|---|---|---|---|---|---|
| 默认束宽 60 | 32 | 30 | 2 | 53/11/0 → **54/10/0** | 1530 → **1566** | 5 / 6 |
| 自适应束宽 90 | 34 | 29 | 5 | 63/1/0 → 63/1/0 | 2239 → **2227** | 2 / 6 |

- 带空扩展的根，就是导出验收里不一致的根，两者完全重合。
- 其余变化的根来自战斗中途升级：
  - Armaments+：q010-o045、q013-o056；
  - Stoke+：q008-o031、q013-o059；
  - 生成牌：q003-o006。
- 束宽 60 下胜负翻转 3 根：q011-o047、q015-o070 负→胜，q013-o060 胜→负。
- 变化只是搜索展开顺序（同一状态少了一种编码），不涉及结算。

### C3 出牌序号

- **原版语义（读码）**：原版按 `CardPlay` 对象引用比较。`OnPlayWrapper` 每次（含重放的每一遍）都新建一个 `CardPlay`，所以序号只是身份的替身。
- **在哪一侧统一**：**在内核一侧**，把内核改为按整场编号，计算式为 `PlayerCounters::last_started_play_ordinal()` = 整场已结束 − 本回合已结束 + 本回合已开始。
- **为什么不在导入处换算**：
  1. 抓取状态因此无需任何换算。导入处换算则要分辨状态来自抓取器还是 Rust，而旧的 Rust 文件没有标记。
  2. 旧的按本回合编号的 Rust 文件也安全：旧值不超过本回合已开始数，新出牌的序号至少是之前各回合出牌数 + 本回合已开始数 + 1，两者不会相撞。

**结果（实测）**：
- **合成复现**：`fr-a-synth` 的 captured12、perturn1、wholefight2 三份请求，新二进制都是恐怖鳗 52。修复前 wholefight2 为 47。
- **锁步对拍**：
  - fight 50 场有差异的步 579 → **216**；
  - step 20 场 65 → **17**；
  - `cardBlockGains[*].playOrdinal` 与 `first{Wah,Cho,Ki}PlayOrdinalThisTurn` 全部消失，`canonical.rs` 无需改动。
- **语料**：只有自适应束宽 90 的 q011-o046 节点数 30952 → 30948，动作序列与成绩都不变。
  - **这一根没能逐个读取方归因**：牌组与生成牌里没有序号的行为读取方。
  - 推断是打包内容随序号数值变化，哈希值不同，置换表的冲突或同分次序随之变化。

### C4 待选项防呆

- **现在的行为（实测）**：
  - `sts2 new` 遇到开局待选项，退出码 1，报「开局停在待选项上（来源 RELIC.TOASTY_MITTENS，5 个候选），根状态格式不能保存待选项，导出会变成另一场战斗；请直接用场景文件求解」。
  - `step-host` 停在选择上时，在标准错误提示不要把响应里的 state 单独喂回。
- **没改的部分**：内核 `export_live_state` 与 `sts2 step`（ffi）在 NeedsChoice 时导出并另给 `pendingChoice`，这是既有协议。
- **为什么不做可导出的待选项**：按约定不做，理由见 SNAPSHOT-FIDELITY 文档——改动大，且与上游只在出牌阶段抓状态的设计相悖。

## 对拍前后（实测，种子 4026，`--max-turns 30`，均经 `run.sh`）

| 模式 | 指标 | 基线 `fork2-base-*` | 终态 `fork2-c4-pending-*` |
|---|---|---|---|
| fight 50 场 | 全程实质一致 | 50 / 50 | 50 / 50 |
| | 实质发散 / 胜负不一致 | 0 / 0 | 0 / 0 |
| | 有差异的步 / 记账 / 未分层 | 589 / 575 / 103 | **216 / 168 / 74** |
| step 20 场 | 有差异的步 / 实质 / 记账 / 未分层 | 69 / 0 / 61 / 8 | **17 / 0 / 13 / 4** |

step 20 场逐次：69（基线）→ 69（A3 后）→ 69（B2 后）→ 65（B3 后）→ 65（C1、C2 后）→ 17（C3、C4 后），只减不增。

终态 fight 50 场仍有的差异类：
- **记账层**：`floorAddedToDeck`、`keywordsAddedFromOutside`、`damageHistory` 若干字段。
- **未分层**：PenNib 计数表示、CeremonialBeast 二阶段、ArtOfWar、充能球原始值、DampenPower 柄号、AutomationPower。

这些基线就有，本轮没有深查。

## 语料前后（实测，`--nodes 2000000 --dop 4`）

| 配置 | 语料 | 变化的根（按修复） | 胜/负/错误 | 折算终局生命合计 |
|---|---|---|---|---|
| 默认束宽 60 | 社区 64 | 32（B3 1、C2 32，重叠 1） | 53/11/0 → 54/10/0 | 1530 → 1566 |
| 自适应束宽 90 | 社区 64 | 34（A2 1、B3 1、C2 34、C3 1，有重叠） | 62/1/1 → 63/1/0 | 2190 → 2227 |
| 两套 | 合成 3 | 0 | 2/1/0 不变 | 104 不变 |

## 求解器对比（重启后实测，`--versus --budget-s 30 --fights 50 --seed 4026`）

| 项目 | VERSUS 文档（30 秒档） | 本轮终态 |
|---|---|---|
| Rust 被拒绝或失败 | 4 场（2 场 `projection_unsupported`、1 场偷窃遭遇按设计不交、1 场 sweep_010 路线被回放拒绝） | **1 场**（只剩偷窃遭遇 `no_request`） |
| 同场对比场数 | 46 | 49 |
| 胜场（同场） | C# 45 / Rust 45 | C# 48 / Rust 48 |
| 生产配置 Rust − C#（同场折算） | −40（Rust 好 4 / C# 好 7 / 相同 35） | −38（4 / 7 / 38） |
| 最佳配置 Rust − C# | −70 | −53（4 / 8 / 37） |
| 游戏内折算（50 场） | C# 4263 / 生产 4223 / 最佳 4193 | C# 4263 / 生产 **4225** / 最佳 **4210** |

- 同场口径的场数与胜场随场数增加而变，与 VERSUS 文档不能直接相减，游戏内口径可以直接比。
- sweep_010 不再被拒：第一轮修了护臂等，那里推断的拒绝原因就是这类内核问题。是第一轮还是本轮的哪一条起作用，没有拆分。
- 运行前后存档等目录无差异。
- 本仓库的锁步宿主 DLL 是旧版，没有 `--versus`，第一次运行因此直接退出（参数错误，没有动任何文件）。按 README 重新 `dotnet build` 宿主后再跑。

## 测试与构建

- **workspace 测试**（实测，重启后重跑）：基线 312 条全过 → 终态 **324 条全过**（新增 12 条）。
  - 任务说明里的「295」是第一轮收尾时的数，之后主线合并带来 sts2-cli 的 17 条，故基线是 312。
- **`cargo test -p sts2-cli`**：45 → **50 条全过**。
- **`cargo build --workspace` 警告**：7 条，与基线同文件同项，只有行号移动。
- **两个独立 crate**（重启后，`--offline`，目标目录放在 `target/fork2/`）：
  - `tools/policy-lab` 编译通过。
  - `tools/transpile-pilot/harness`：本工作副本里没有生成文件，按其 README 第 1、2、3、6 步重新提取并生成后编译通过。
  - 转译行为对拍 `--seeds 40`：86 张全部一致，20640 个用例、43356 次状态比较。两边都报错的仍是 Blaze、DemonicShield，Feed 的 raw-neq 仍是 93。与 TRANSPILE 文档相同，**没有因本轮修复出现分歧**。
- **存档目录**：本轮全部锁步与对比运行（`target/lockstep/fork2-*`），`run.sh` 的前后比对（存档、mods、CombatSolver/Sentry 目录）均无差异。每次运行前 `pgrep -x SlayTheSpire2` 都没有游戏进程。

## 新发现的问题（已追加到 KNOWN-ISSUES）

1. **循环里逐张自动出牌遇到嵌套选择**（读码推断，未构造实例）：
   - ChoChorus：遇到待选项直接 break，跳过剩余的牌；
   - BeatDown、Catastrophe、TheFool：不检查待选项，可能覆盖待选项。
2. **开局待选项不能导出**：作为接口约定问题记录，附 C4 的防呆。

## 最不确定的地方

- **C3 后 q011-o046 少 4 个节点**：只做了推断性归因，没有逐个读取方核实。
- **B1、B2 的语料与对拍都没有变化**：只有单元测试覆盖。B1 改变的是结算后钩子之间的先后，语料里有没有依赖这一先后的组合，没有逐根回放核实。
- **抉择去掉提前 break**：属于顺带对齐原版，语料里没触发。

## 结果目录

- 批跑与测试：`target/fork2/<条目>/`，每条一个目录，含 `community-{b60,ad90}.json`、`synthetic-*.json`、`cmp-*.txt`、测试输出、警告、当时的 `sts2` 二进制。`c1-fields`、`c2-emptyext`、`c4-pending` 另有导出验收 `accept-*.txt`。
- 对拍：`target/lockstep/fork2-*`。
- 求解器对比：`target/lockstep/fork2-versus-t30`，汇总在 `target/fork2/versus/summary.json`。
- 转译对拍：`target/fork2/transpile-m3.{txt,json}`。
- 脚本：`target/fork2/{reg,bench,lock,accept,memwait}.sh`。
