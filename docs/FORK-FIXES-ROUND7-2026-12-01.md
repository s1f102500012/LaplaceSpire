# 分叉后第七轮修复：对拍器查出的 4 个规则错、Jackpot 终局一例与清单余项（2026-12-01）

分支 `fix/kernel-round7`，起点 `0bd04c0`（抓取缺口分支，含主线全部内容与新的比较层）。改了 `sts2-kernel`（`hooks.rs`、`state.rs`、`commands/autoplay.rs`、`ordering.rs`）与 `sts2-content`（`cards/colorless_special.rs`、`cards/fool.rs` 与测试）；没有改 `sts2-types`、`sts2-search`（含 `packer.rs`：本轮没有状态结构变化）、`sts2-cli`、`tools/lockstep-host/`、上游副本。

标注约定同前：「实测」是本轮运行的输出；「读码」是读两边源码确认的。原版真值用自己的话转述，不摘录源码。

## 结论

- **对拍器查出的 4 个真错全部修好**，每条一个提交、一条修复前失败 / 修复后通过的单元测试，并各用对应的复现包离线重放（`sts2 step-host` 跑复现包里的请求、`sts2 diff-state` 对真游戏状态，不经过对拍器的归一化）：**4 个复现包修复后与真游戏都是 0 处差异**。
- **Jackpot 终局一例在第六轮代码上仍不一致**：原因不在 `is_in_progress` 的时机，而是 Jackpot 自己用「正在结束」整段跳过了生成。已修；同类排查了牌效果里全部 32 处「正在结束」判断，另修 3 张（PunchOfJoy、Growth、TheSun），其余与原版命令自身的判断等价。
- **清单余项**：星费全局修正改为只对战斗牌堆里的牌生效（现有内容不可观察）；Decimillipede 那条核实为与原版一致、未改代码；「钩子与牌效果里的抽牌洗牌选择不当场等待」需要大改，留着。新记入未修复 1 条（生成牌通用入口不查「进行中」，大概率无影响）。
- **`cargo test --workspace --release -j 4`：430 条全过（本轮新增 6 条单元测试）**。

## 汇总

| # | 条目 | 提交 | 测试 | 原版依据 | 定向重放 |
|---|---|---|---|---|---|
| 1 | PaperPhrog 只认玩家本人的攻击 | `2842a06` | `cards_regent_necro::paper_phrog_ignores_osty_attacks_on_vulnerable_enemy` | 读码 | `cg-f128` `f128-s010`：`intendedHpLoss` 22 → 19，对真游戏 0 处差异（实测） |
| 2 | 卡牌格挡记录按 Move 标志记 | `83465c5` | `powers_n_z::unmovable_counts_unpowered_move_block_from_entrench` | 读码 | `cg9-hr-4026-a` `f89-s012`：`cardBlockGains` 少一条 → 一致，0 处差异（实测） |
| 3 | 自动打出牌堆里的牌按原牌堆算费用 | `02b81a7` | `powers_n_z::autoplay_from_draw_pile_prices_card_in_draw_pile_not_play` | 读码 | `cg1-all-7003` `f53-s006`：`zeroCostAttacksStartedThisTurn` 3 → 2，0 处差异（实测） |
| 4 | 减最大生命的连带失血补来源与 Move | `9cf96c1` | `cards_regent_necro::brightest_flame_max_hp_loss_damage_has_card_source_and_move` | 读码 | `cg9-hr-4026-a` `f69-s009`：来源 / 来源牌 / 标志三处差异 → 0 处（实测） |
| 5 | Jackpot 致死后仍掷 3 次生成 | `e898f12` | `cards_regent_necro::jackpot_kill_still_generates_three_cards_while_ending` | 读码 + 对拍终局实测 | 没有复现包（终局比较不存包），只有单元测试 |
| 5b | 同类：PunchOfJoy、Growth、TheSun | `8e8be16` | `cards_fool::punch_of_joy_kill_still_shuffles_sadness_with_card_selection_rng` | 读码 | 无（Growth、TheSun 没有单独用例） |
| 6a | 星费修正只问战斗牌堆里的牌 | `26da99b` | 无（现有内容不可观察） | 读码 | — |
| 6b | Decimillipede 死亡段执行跟进招式 | 未改代码 | — | 读码：与原版一致 | — |

## 1. 逐条

### 1.1 PaperPhrog（`2842a06`）

- **原版（读码）**：易伤的乘法修正里，纸蛙是从「攻击者自己的玩家」身上取的；Osty 是怪物生物，没有玩家，所以 Osty 的攻击打易伤敌人只乘 1.5。同一处的 CrueltyPower 则显式在攻击者没有时再查宠物主人。
- **Rust 原来**：易伤倍率钩子在攻击者是玩家**或宠物**时都把玩家遗物列为监听者，纸蛙臂只看目标，得 1.75。
- **改法**：只在攻击者是玩家本人时列遗物；宠物仍经「主人身上的能力」拿到 CrueltyPower。
- **测试**：Osty 的 Rattle 打易伤敌人 7 × 1.5 → 10（原来 12），随后玩家本人的 Strike 6 × 1.75 → 10，确认纸蛙对玩家仍生效。
- **同类排查（读码）**：原版里认宠物主人的遗物 / 能力一共 13 个（BoneFlute、HandDrill、RegalPillow、NecroMastery、SicEm、DieForYou、WuppysLoyalty、Underworld、PersonalHive、Suck、Vulnerable 里的 Cruelty、ReaperForm、Calcify）；Rust 里认宠物的 10 处逐个对上，多认的只有这一处。成对的 PaperKrane 在无力倍率里看的是目标（是不是玩家），Rust 一致，不受影响。

### 1.2 卡牌格挡记录（`83465c5`）

- **原版（读码）**：每次因出牌获得格挡（结算后大于 0）都记一条格挡历史，不论标志；唯一的读者 UnmovablePower 只数本回合「带 Move 标志」的、按出牌去重。Move 不看 Unpowered，所以 Entrench（无力 + 招式）也算一次。
- **Rust 原来**：只记「有 Move 且没有 Unpowered」的。
- **改法**：三个记录入口改为只看 Move（Rust 只存会被读的那部分，与抓取器导出的口径相同）。
- **测试**：带 Unmovable 1 层，先 Entrench（5 → 再得 5×2）、再 Defend：原版第二张不翻倍，共 20；原来 25。

### 1.3 自动打出的费用时机（`02b81a7`）

- **原版（读码）**：自动打出只在牌不属于任何牌堆（刚生成的牌）时才先放进打出区；从抽牌堆、弃牌堆、消耗堆自动打出的牌留在原处，本次出牌的能量值与星值在原牌堆里算，之后进入出牌流程时才移进打出区。读本次能量值的有 FeralPower（数本回合 0 费攻击）、RightHandHand、IvoryTile、IntimidatingHelmet、OneForAllPower，都随之一致；「本回合第几张」类计数在出牌开始时加，与牌堆无关。
- **Rust 原来**：`from_cards` 一律先移进打出区再算费用；VoidForm 只认手牌 / 打出区，因此生效。
- **改法**：`play_cards_core` 只把牌堆为空的牌先放进打出区；不能打出、没有目标两个直接进结果堆的分支照原版先进打出区。从抽牌堆顶连续打出（Mayhem 类）原版本来就先移进打出区，Rust 不变。
- **测试**：VoidForm 2 层，从抽牌堆自动打出 Strike：抽牌堆里费用 1，`zeroCostAttacksStartedThisTurn` 应为 0（原来 1）。

### 1.4 减最大生命的连带失血（`9cf96c1`）

- **原版（读码）**：减最大生命低于当前生命时，先按差值造成伤害：有来源牌时标志是「不可格挡 + 无力 + 招式」、来源牌为这张牌、来源是牌的主人；没有来源牌（PaperCutsPower、事件、遗物）时只有「不可格挡 + 无力」、没有来源。
- **改法**：`colorless_special::lose_max_hp` 加来源牌参数，Brightest Flame 传自己。PaperCutsPower 用的是另一份同名函数，照原版不传来源，没动。
- **按标志 / 来源过滤、可能被这一下触发的读者（读码）**：RupturePower 有来源牌时把加力量推迟到这次出牌结束（原版同样）；只看 Move 的读者都是格挡类或怪物能力，不受影响；伤害历史里读来源的两处要求承伤者是敌人。

### 1.5 Jackpot 致死与同类（`e898f12`、`8e8be16`）

- **原版（读码）**：Jackpot 打完伤害后不判战斗是否正在结束，照样从本角色的 0 费牌里独立掷 3 次；加生成牌的命令只在战斗已不在进行中时返回，正在结束时仍记一次生成，只是放进牌堆这一步因正在结束不做。生成钩子的监听者迭代在正在结束时一个也不给，两边都空转，所以可观察的只有随机数与生成计数。
- **当前代码**：第六轮之后「进行中」只在动作边界变假，但 Jackpot 自己用「正在结束」整段跳过，仍少掷 3 次、少记 3 次（单元测试修复前失败，实测）。
- **改法**：去掉 Jackpot 的结束判断；循环里只在「不在进行中」时停（对应原版命令的那个判断）。
- **同类排查（读码，32 处）**：逐处看原版对应命令自身的判断（选牌命令、抽牌、施加能力、获得格挡、升级、变形、自动打出都会在正在结束时直接返回）。不一致的 3 处：PunchOfJoy / Growth 原版在攻击 / 获得格挡后照常用 CombatCardSelection 洗手牌里的 Sadness，只有变形不做，Rust 连洗牌一起跳过（这条流整局共用，PunchOfJoy 打死最后一个敌人时常见）；TheSun 原版正在结束时仍记两次生成。改法同上。其余 29 处等价；另发现 `the_devil_play_top_of_draw_with_upgrade` 没有调用者（死代码，未动）。

### 1.6 清单余项

- **星费（`26da99b`）**：原版只在牌位于战斗牌堆时问星费修正钩子。`resolve_star_cost` 补上判断；引擎可打出判断只问手牌，不需改。现有两个监听者本来只认手牌 / 打出区，所以写不出修复前失败的用例。
- **Decimillipede（未改代码）**：原版死亡的段不移出战斗，敌方回合对仍在战斗里的生物照常执行招式、不看死亡；攻击命令在攻击者已死时不出伤害，Rust 同样。条目改写为与原版一致，移到已修复。
- **钩子与牌效果里的抽牌洗牌选择（留着）**：要给每个「抽牌后还有步骤」的牌效果和回合结束各步加续行点，牵涉续行帧与搜索打包，属大改。

## 2. 定向重放的做法

复现包在抓取缺口任务的对拍目录里（`target/lockstep/<批>/repro/<层>/<类>/<场-步>/`）。每个包：用新二进制 `sts2 step-host` 跑包里的 `step-request.json`（对齐状态 + 对齐后全部动作），与包里旧的 Rust 输出比（确认只差这一类），再与真游戏状态 `s_k1.json` 比（`--canonical`，对拍器的忽略表，**不经过归一化**）。4 个包修复后对真游戏都是 0 处差异（只剩忽略表里的 `characterId`、`effectiveMaxEnergy`、牌堆外引用）。没有启动游戏、没有跑对拍器本身。

## 3. 新记入「未修复」的条目

1. 生成牌的通用入口不检查「战斗是否在进行中」（`add_generated_card_to_combat`；大概率无影响，只在战斗结束之后的钩子里生成牌时不同）。

## 4. 统一回归里值得重点看的

- **第 3 条**影响所有经 `from_cards` 自动打出、且牌原本在抽牌堆 / 弃牌堆 / 消耗堆的情形（Uproar、Catastrophe、TheFool、BeatDown、Sly 弃牌后自动打出等）：牌进打出区的时机后移了，任何看「牌所在牌堆」的费用修正、ShouldPlay 钩子在这一段看到的都是原牌堆。对拍里看实质发散与 `player.counters.*`。
- **第 2 条**让 `cardBlockGains` 多记「无力 + 招式」的格挡：搜索打包按序编码这份记录，同一局面的打包结果会变，置换表 / 克隆去重的结果可能随之微变。
- **第 5 条**改变了致死那一步之后 CombatCardSelection / CombatCardGeneration 的推进与生成计数，只影响终局状态，不影响胜负；终局比较里看这几类是否清零。

## 5. 最不确定的

- 第 3 条：Rust 的 `from_cards` 调用方有 20 多处，我按原版 `AutoPlay` 的统一语义改，没有逐个确认每处 Rust 调用时牌的牌堆与原版一致（例如刚生成、Rust 已提前放进某牌堆的牌会被当作「在牌堆里」）。
- 第 5b 条：Growth、TheSun 只能靠获得格挡 / 抽牌 / 加能量的钩子打死最后一个敌人才触发，没有构造用例。
- 第 6a 条没有能在修复前失败的测试。

## 复现

```bash
set -o pipefail; cargo build -p sts2-cli --release -j 4 2>&1 | grep -E "^error|Finished"
cargo test --workspace --release -j 4
# 定向重放（以第 1 条为例，复现包在抓取缺口任务的对拍目录里）
target/release/sts2 step-host <复现包>/step-request.json > r.json
target/release/sts2 diff-state r.json <复现包>/s_k1.json --canonical --ignore-file tools/lockstep-host/ignore.txt
```
