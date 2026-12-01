# 分叉后第一轮修复：KNOWN-ISSUES 的 9 条（2026-11-30）

分支 `fork/known-issues`，起点 `c54fa9d`（分叉点标签 `upstream-pristine`）。九条都已修复，每条一个提交；另有一个清理提交、一个清单提交。逐条做法：先读 `.local/decompiled/` 里的原版源码，写一条修复前会失败的测试，再做最小修改；随后跑三项回归：workspace 测试、锁步对拍、语料批跑对比。

标注约定：「实测」是本轮运行的输出；「读码」是读两边源码确认的；「推断」是没有验证的判断。

## 汇总

| # | 条目 | 提交 | 原版依据 | 新增测试 | 对拍变化（fight 50 场） | 语料变化的根 |
|---|---|---|---|---|---|---|
| 1 | 射击牌入堆自动补箭位 | `c59abe3` | `CardPile.AddInternal`、`PlayerCombatState.GainArrow` | 1（`cards_fool.rs`） | 箭位 3 次实质发散消失（f02-s8、f09-s15、f10-s14），6→3 | 0 |
| 2 | 臂甲 Vambrace（导入空牌引用） | `a17480b` | `Vambrace.ModifyBlockMultiplicative` / `BeforeCombatStart`、`UnsettlingLamp.BeforePowerAmountChanged` | 1（`relics_n_z.rs`） | f10-s5 格挡发散消失，3→2 | 0 |
| 3 | 压缩 Compact 的手牌顺序 | `ab3ed18` | `Compact.OnPlay`、批量 `CardCmd.Transform`（`PileIndexSort`） | 1（`cards_defect.rs`） | f17-s38 手牌顺序发散消失，2→1 | 2 |
| 4 | 星费修正钩子的 `< 0` 守卫 | `060d376` | `Hook.ModifyStarCost` | 1（`relics_a_m.rs`） | f09-s10 实际费用发散消失，1→0；实际费用不同的步 1→0 | 0 |
| 5 | 自伤牌的伤害来源 | `45432e4` | `CreatureCmd.Damage(ctx, target, .., cardSource, cardPlay)` 重载（dealer = `cardSource.Owner.Creature`） | 1（`cards_colorless.rs`）+ 1 条断言（`potions_orbs_ench.rs`） | 记账层 `damageHistory[*].dealerCreatureHandle` 55 步→0；有差异的步 606→589 | 0 |
| 6 | 伤害记录的追加顺序 | `88932ab` | `CreatureCmd.Damage` 按 `DamageResults.AllResults()` 调 `History.DamageReceived` | 1（`cards_regent_necro.rs`） | 无变化：对拍器把 damageHistory 当多重集比较；另用复现包核对了顺序 | 0 |
| 7 | 启迪 Enlightenment | `bb2dfcc`（清理 `c89e929`） | `Enlightenment.OnPlay`、`CardEnergyCost.SetThisCombat/SetThisTurnOrUntilPlayed`、`LocalCostModifier.Modify` | 1（`cards_colorless.rs`） | f03-s15/s16 的 `localEnergyModifiers` 记账差异消失 | 0 |
| 8 | 追命之刃 SeekingEdge | `f86fc2f` | `SeekingEdge.OnPlay` / `OnUpgrade` | 1（`cards_regent_necro.rs`） | 无变化（50 场里没打出过这张牌） | 0 |
| 9 | 幽灵种子 GhostSeed | `d38c71a` | `GhostSeed.AfterCardEnteredCombat` / `CanAffect`、`CardModel.AddKeyword` | 1（`relics_a_m.rs`） | 无变化（50 场里没有这件遗物） | 0 |

另有两个提交：
- `c89e929`：删除启迪改完后没有调用者的两个辅助函数，消掉因此新增的两条 dead_code 警告。
- `149ba7a`：KNOWN-ISSUES 的「已修复」一节补上提交哈希，并追加本轮新发现的 4 条。

## 原版与清单描述有出入的地方（读码）

- **自伤牌（5）**：清单只点了 Wither、Toxic、Burn、Decay、Regret 五张。逐个核对原版后：
  - BadLuck、Beckon、Infection 也走同一个重载，Rust 同样传了空来源；
  - 附魔 Corrupted 的 OnPlay 自伤也是这样。
  - 合计 9 处，一并修了。RoyalPoison 原版显式传 `null` 来源，Rust 本来就是 None，没动。
- **追命之刃（8）**：清单说 `StackType` 为 Single。但原版 `PowerCmd.Apply` 遇到已有的能力时走 `ModifyAmount` 叠加，Single 只影响图标上显示不显示层数。所以连打两张是 2 层，与 Rust 一致，测试按 2 层写。
- **压缩（3）**：两张状态牌相邻时，移除后记下的下标相同。原版 `List.Sort` 在 16 个元素以内用插入排序，相等的键保持原顺序；Rust 用的稳定排序结果相同。
- **启迪（7）**：清单写的是「加修正」。原版的写法还意味着：
  - X 费牌和不能打出的牌也会拿到这条修正，只是计费时直接返回，等于没有；
  - reduceOnly 修正不是无条件覆盖，所以 Rust 里不再写 `temp_cost_override_*` 覆盖值字段（这些字段不参与计费）。
- **护臂（2）**：修在导入处，不修读取方，原因如下：
  - 内核自己表示「空引用」的方式是字段缺失（`remove_field`），所以没有 intValue 的 `CardHandle` 导入时直接跳过；
  - `get_card_handle` 的另一个使用者 UnsettlingLamp、PenNib 的内联读取都随之拿到 None；
  - 带 `> 0` 守卫的读取方结果不变；
  - 规范化本来就把空柄和缺失当成相同，对拍口径不变。
- **伤害记录顺序（6）**：只改了写历史的顺序。原版的结算后钩子和返回结果也按 `AllResults()` 的顺序，Rust 在这两处同样是反的。返回结果还被调用方使用，所以这两处没有改，另记入清单（见「新发现」）。

## 锁步对拍前后对比（实测，种子 4026，`--max-turns 30`，均经 `run.sh`）

| 模式 | 指标 | 基线 `fork-base-*` | 终态 `fork-final-*` |
|---|---|---|---|
| fight 50 场 | 全程实质一致的场 | 46 / 50（前 20 场 17 / 20） | **50 / 50**（前 20 场 20 / 20） |
| | 实质发散次数 | 6 | **0** |
| | 胜负不一致 | 0 | 0 |
| | 有差异的步 / 记账层 / 未分层 | 608 / 594 / 103 | 589 / 575 / 103 |
| | 实际费用不同的步 | 1 | 0 |
| step 20 场 | 有差异的步 | 76 | **69** |
| | 实质层 / 记账层 / 未分层 | 2 / 63 / 12 | 0 / 61 / 8 |

基线 6 次实质发散的去向：
- 3 次箭位：fix1 后消失；
- 1 次 Vambrace：fix2 后消失；
- 1 次 Compact：fix3 后消失；
- 1 次星费 -1 对 0：fix4 后消失。

**剩余实质发散：无**，两种模式都是 0。

step 20 场有差异步数的逐次变化：

| 时点 | 有差异的步 |
|---|---|
| 基线 | 76 |
| fix2 后 | 72 |
| fix4 后 | 71 |
| fix6 后 | 70 |
| fix9 后 | 69 |
| 终态 | 69 |

只减不增。

fight 50 场的未分层步数先降后升，原因如下：
- 逐次变化：基线 103 → fix1 后 85 → fix2 后 89 → fix3 后 103，之后不变。
- 原因：实质发散变少，重新对齐的次数也随之变少，Rust 自己的状态一路走下去。基线里本来就有的未分层差异，于是在更多步上延续。
- 实测：两条延续得最明显的是
  - f10 的 `LouseProgenitor._curled`：原来在 s5、s14 两次对齐时被抹掉；
  - f17 的 `PenNib._attacksPlayed`：原来在 s38 对齐时被抹掉。
- 逐步比较新旧 `steps.jsonl` 确认：没有出现基线里没有的差异类。

终态仍有的未分层差异类：
- **LouseProgenitor._curled**：已查明，记入清单（见「新发现」）。
- **PenNib._attacksPlayed**：只是表示不同，不是错误（读码）。原版的 setter 存 `% 10` 的值；Rust 存累计值，判断时用 `next % 10 == 0`。所以 Rust 11 对原版 1 是等价的。
- **其余各类**（`CeremonialBeast._isInSecondPhase`、`ArtOfWar._previousTurnHadNoAttack`、充能球原始值、`DampenPower._downgraded` 柄号、`AutomationPower._cardsLeft`）：基线即有，本轮没有深查，也从未伴随实质发散。

## 语料前后对比（实测，束宽 60，`--nodes 2000000 --dop 4`）

- 社区 64 根：基线到终态，共 **2 根**结果有变化，都在 fix3（压缩）：

  | 根 | 变化 | 为什么受影响 |
  |---|---|---|
  | `q007-o028-defect-axebots-normal` | 第 53 步起分叉；胜、掉血 22 不变；节点 10753 → 10153 | 牌组里有压缩+ |
  | `q012-o054-defect-test-subject-boss` | 第 90 步起分叉；胜、掉血 0 不变；节点 17822 → 15705；动作 101 → 103 步 | 牌组里没有压缩。按前缀回放基线动作核实：第 68 步打出了战斗中随机生成的压缩+ |

- 其余各条的语料都是 0 根变化，每条都能解释：
  - 星费、启迪、追命之刃：场景里没有星费修正来源（辉煌围巾、虚空形态）、启迪、追命之刃。
  - 箭位：场景里没有非愚者角色带射击牌。
  - Vambrace：场景建局不经过导入，空字段本来就是缺失。
  - 自伤来源、历史顺序：有 3 个场景带自伤牌，但 Rust 的读取方对玩家自伤条目的来源和顺序不作区分。所有状态一致地变化，状态之间的相等关系不变。
  - 幽灵种子：有 2 个场景带这件遗物，0 根变化。推断原因是战斗中没有不带虚无的基础打击/防御中途进入战斗，没有逐根回放核实。
- 合成 3 根：每一步都 0 根变化。
- 节点合计 325 164 → 322 447，胜负 52 / 12 不变。
- **遗憾值**：`tools/reference.py regret`，回放器用新编的 `target/release/sts2`。结果 **485 → 485**，变化的两根前后都是胜、掉血相同。
- 没有解释不了的变化。

## 测试与构建（实测）

- `cargo test --workspace -- --skip throughput`：286 → **295** 条全过。
  - 新增 9 条测试，外加 1 条断言补在已有的附魔端到端测试里。
  - 不含 sts2-cli 时 258 → 267。
- `cargo test -p sts2-cli`：28 条全过，未改。
- `cargo build --workspace` 的警告：与基线相同，7 条、同文件同项，只有行号移动。fix7 曾新增 2 条 dead_code，已由 `c89e929` 消掉。
- `tools/policy-lab`：`cargo build --release --offline --manifest-path tools/policy-lab/Cargo.toml --target-dir target/policy-lab/build` 编译通过。
- 存档目录：本轮全部 17 次对拍运行（`target/lockstep/fork-*`），`run.sh` 的前后比对（存档、mods、CombatSolver/Sentry 目录）均无差异。每次运行前 `pgrep -x SlayTheSpire2` 都没有游戏进程。

## 没修成的条目

无。清单里的「抓取器与内核的接口约定问题」（出牌序号的编号基准）按约定不在本轮范围，没动。

## 新发现的问题（已按格式追加到 KNOWN-ISSUES 的未修复部分）

1. **伤害结算后钩子的遍历顺序**
   - 原版按 `AllResults()` 的顺序（先原目标）调结算后钩子，Rust 相反。
   - 影响判断：不确定（读码）。
2. **宠物承伤时缺少 blockRedirect 条目**
   - 打 Osty 而格挡在玩家身上时，原版多一条玩家的伤害记录，也多对玩家触发一次结算后钩子。
   - 影响判断：不确定（读码）。
3. **LouseProgenitor 的 Curled**
   - CurlUpPower 触发时 Rust 不设这个标志；Rust 写在私有字段，抓取器导出在 setupFields。
   - 原版这个标志只控制动画，影响判断：大概率无影响（读码 + 锁步实测从未伴随实质发散）。
4. **命令行场景建局没有愚者的基础箭位**（`sts2-cli/src/scenario.rs:277`，内核 `start_combat` 也不建）
   - 愚者开战 0 箭位。
   - 本轮语料没有愚者，不受影响；会改变结果是推断。

## 其他说明

- 数值审计：fix8 之后 `tools/check_card_numbers.py` 对追命之刃的升级层数检查输出会变（5 → 1），属预期；`tools/` 下的脚本和人工结论表没改。
- 提交信息里有两处中文名没有核对官方本地化（本机没有原版中文文本）：fix5 标题里的「腐化附魔」（Corrupted）、fix9 标题里的「幽灵种子」。清单里沿用原有写法，并标了「官方中文名未核对」。
- 结果目录：
  - 批跑：`target/fork/{base,fix1-arrow,…,fix9-ghostseed,final}/`（每个目录里有 `community-b60.json`、`synthetic-b60.json`、`cmp-*.txt`、`test-workspace.txt`、当时的 `sts2` 二进制；基线与终态另有 `regret.txt`、`warnings.txt`）。
  - 对拍：`target/lockstep/fork-*`（fight 50 场 11 次、step 20 场 6 次）。
