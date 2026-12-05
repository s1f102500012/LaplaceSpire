# 第十轮规则修复：定位与实施（2026-12-03）

**状态**：第 0 节是实施结果（已编译、已测试，内核一侧用复现材料离线重放验证；没有跑宿主、没有真游戏对拍）。第 1–5 节是实施前的只读定位，保留原文，其中与实施结果不符的地方以第 0 节为准。

## 0. 实施结果

分支 `fix/kernel-round10`。验证方法（实测）：用 `sts2 step` 在 p3all 外壳存下的复现材料（`root.json` + `route.json`）上重放，与 `info.json` 里记下的真游戏值比较：
- 终局字段类：比 relicCounters / deckFields 的真游戏值；
- `live_map_fail`：重放到失败那一步，比 Rust 手牌与报错里列出的真游戏手牌（按牌 ID + 升级级数的多重集）；
- 结束时机类：比「Rust 在第几步结束」与真游戏的 `executed`；`rust_ended_live_ongoing` 看路线放完时 Rust 是否仍有敌人活着。

真游戏一侧只有这些已记录的值，没有新的真游戏运行。

| 条目 | 结论 | 提交 | 复现材料重放（修前 → 修后，实测） |
|---|---|---|---|
| 1 双截棍不计疯狂科学 | **已修** | `8bee9b4` | NUNCHAKU.AttacksPlayed 15 / 15 与真游戏一致（修前 0 / 15）；同局 3 份 `live_rejected`（EnergyCostTooHigh）在被拒那一步 Rust 能量由 1 变 0，与真游戏的 energy=0 一致 |
| 2 降级时重置遗传算法成长量 | **已修** | `768bb39` | 遗传算法 deckFields 84 处（42 份复现材料、28 个分支，全部 KNIGHTS_ELITE）全部一致（修前 0 / 84） |
| 3 KNIGHTS_ELITE 其余失配 | **已修（Defect 的牌）** | `ccec086` | 见下表；SOUL_NEXUS_ELITE 的 12 场全部属于第 1 条（10 场终局 relicCounters + 2 场 live_rejected），已一并修好 |
| 4 恐惧模式试点的 missing power handle | **读码定位了路径，没修** | — | 没有复现材料，见 0.4 |

### 0.1 双截棍（第 1 条）

- **根因（实测 + 读码）**：通用分发 `relics::dispatch_hook` 的 Nunchaku 分支用静态元数据判类型；疯狂科学的静态类型不是 Attack。快路径（`lib.rs` 的 AfterCardPlayed 扁平分发）早就单独解析了疯狂科学。
- 实战走到通用分发，是因为同一次分发里排在前面的遗物（这一局是钢笔尖）先把遗物缓存置脏，后面的监听者改走通用分发（读码：`dispatch_cached_listener_if_eligible_monomorphic`）。
- **改法**：改用 `content.card_resolved_type`，与钢笔尖同一口径。
- **单元测试**：`relics_n_z.rs::nunchaku_counts_mad_science_resolved_as_attack`，直接调通用分发与快路径各一次。修前失败（计数 1，应为 2），修后通过。
- 全仓只有这一处在 AfterCardPlayed 语义下用静态类型（读码，`relics/` 与 `powers/` 下的 `fast_card_meta(...)` 其余用途都是看 X 费标志）。

### 0.2 遗传算法降级（第 2 条）

- **改法**：内容层实现 `card_on_downgrade`（`cards/mod.rs`）：遗传算法删掉 `GeneticAlgorithm._increase`，读取处回到「规范 3 + 升级级数」。重新升级时 `on_upgrade` 见字段不存在，走缺省 4。
- **单元测试**：`cards_defect.rs::genetic_algorithm_increase_follows_dampen_downgrade_and_restore`。降级期间打出，牌组版本 +3；还原后再打出，再 +4。修前失败（+4），修后通过。

### 0.3 KNIGHTS_ELITE 其余失配（第 3 条）

**根因（实测定位 + 读码）**：同一机制。DampenPower 的施加者 MagiKnight 在玩家一次打出途中死去（被攻击、充能球激发或被动打死），会依次发生：
1. 原版 `DampenPower.AfterDeath` 移除 Dampen；
2. `AfterRemoved` 把所有被降级的牌当场 `CardCmd.Upgrade` 回去，**包括正在打出的这张**；
3. 原版的动态变量（`DynamicVars.Cards`、`Repeat`、`Increase`……）和 `IsUpgraded` 在用到时才读，所以这张牌后半段的效果按升级后的数值结算。

内核的 `on_play` 在开头取 `upg` 快照，后半段仍按未升级算。

定位过程举例，LKQ-DEFECT-0101 41-2-0：
- 第 5 回合的火箭拳被回响形态打两次：第一次没打死 MagiKnight，第二次打死。
- 第二次的抽牌，原版按升级后抽 2，内核抽 1，于是少抽一张带 Hexed 的打击。
- 这张打击本应在回合末被虚无消耗；内核里它留在抽牌堆，第 6 回合被抽进手牌，与真游戏不一样。
- 加调试输出（只在本地，已撤掉）确认了次序：第一次打出抽牌 → Dampen 移除 → 第二次打出抽牌，且第二次抽牌时 `upg=false`、牌的升级级数已经是 1。

**改法**：`defect.rs` 加 `is_upgraded_now`，凡是在可致死的命令（攻击、伤害、充能球生成 / 激发 / 被动）之后才用到的升级相关数值，改为现读。逐张核对原版的读值时机：
- 抽牌数：火箭拳、刮削、冷静头脑；
- 集中：聚焦打击；
- 打出上限：FTL；
- 易伤 / 虚弱层数：光束射线、直击双眼、虚无；
- 第二次被动：特斯拉线圈、黑暗；
- 循环次数：混沌、吞噬暗影、冬眠（原版 `for` 每轮都读 `Repeat`）；
- 爪击：Increase 在攻击之后才读。
- 不改的：Multicast、Tempest（原版在循环前就算好次数）。

爪击另外按原版 `AfterDowngraded` 补了降级：`Damage` 回到规范 3 再加回战斗中累积的额外伤害（内核的 `Claw._damage` 是合在一起的值，减去升级部分），`Increase` 回到规范 2。

**单元测试**（`cards_defect.rs`，修前两条都失败、修后通过）：
- `rocket_punch_draws_upgraded_count_after_killing_dampen_caster`
- `claw_fields_follow_dampen_downgrade_and_restore`

**复现材料重放（实测，基线 = 主线、修后 = `ccec086`）**：

| 类别 | 局 / 份数 | 修前 | 修后 |
|---|---|---|---|
| `live_map_fail`（失败步手牌比对） | 0090、0101、0140、0159、0187 ×3、0234、0246 ×3（11 份） | 11 份手牌都不同 | 11 份全部一致 |
| `live_map_fail` | 0201 ×3 | 手牌不同 | 修后 Rust 多抽一张牌，路线第 26 步全息影像的选择下标（按修前的弃牌堆排的）越界。按牌柄换成修后弃牌堆里同一张牌的下标后重放到第 36 步，手牌与真游戏一致 |
| 终局生命 | 0008 两个分支 | 内核 63 / 65，真游戏 67 / 69 | 67 / 69，一致 |
| 真游戏先结束 | 0078（真游戏第 49 步结束）、0210（第 39 步） | Rust 第 52 / 41 步才结束 | 第 49 / 39 步结束，一致 |
| 内核先结束（真游戏放完路线仍在打） | 0071、0105 | Rust 放完路线时敌人全灭 | 0071 剩 FLAIL_KNIGHT 2 点、0105 剩 SPECTRAL_KNIGHT 5 点，与「真游戏仍在打」一致 |

按改动分批重放（实测，用中间版本的二进制）：
- 只改火箭拳与特斯拉线圈：0101、0159、0187、0201（改选择下标后）、0234、0246 已经一致；
- 加上刮削等其余现读：0090、0140 一致；0008、0078、0210 在这一版里第一次重放就已一致（没有单独测前一版）；
- 加上混沌 / 吞噬暗影 / 冬眠的循环：0105 一致；
- 加上爪击：0071 一致。

**没有修的同类**：其他角色与无色牌的 `on_play` 里同样有「先攻击、后用 `upg` 快照」的写法（粗扫约 40 处：Regent、Necrobinder、Silent、Fool、无色牌）。它们只在 KNIGHTS_ELITE 里 MagiKnight 被这张牌打死时才有差别。这一轮的数据只有故障机器人，所以没动，留到下一轮按原版逐张核对。

### 0.4 恐惧模式试点的 `missing power handle N on creature CreatureHandle(1)`（第 4 条，只读码）

- **出处（读码）**：这句报错只有一处会产生：`sts2-content/src/powers/mod.rs::resume_hook_choice`。玩家能力的钩子发起选择后，接着结算时，按记下的能力柄在玩家身上找不到这个能力。
- 会发起这种选择的玩家能力只有：
  - EntropyPower、ToolsOfTheTradePower、TyrannyPower（AfterPlayerTurnStart）；
  - ForegoneConclusionPower（BeforeHandDraw）；
  - StratagemPower（AfterShuffle）。
  - 故障机器人能拿到的是无色的熵与谋略。
- **可能的路径（推断）**：
  1. `engine.rs` 的 `setup_player_turn` / `run_after_player_turn_start` 在钩子发起选择之后、交出选择之前，还会先跑 `run_player_side_turn_start_and_orbs`，即 AfterSideTurnStart 钩子与充能球的回合开始效果。这段里如果有效果移除了发起选择的那个能力，结算时就找不到。
  2. 谋略的 AfterShuffle 发生在某张牌的抽牌途中，选择挂起时那张牌后面的效果与其它钩子还会继续跑。
  3. 状态导出 / 导入时，续行帧里的能力柄按「在生物身上的序号」换算（`snapshot.rs::map_pending_power_listeners`）。搜索的打包器保留原柄，不经过这条路（读码），所以可能性小。
- **值不值得本轮修**：不值得先改。约 8000 局里 2 次，只让这一场求解失败。没有复现材料，三条路径都只是推断，凭读码改续行次序有误伤正常路径的风险。
- **建议**：外壳在求解器报 InternalError 时把根状态与请求存成复现材料。拿到一份之后，用 `sts2 solve` 复现，按报错的能力柄查是哪一个能力、在哪一步被移除，再定修法。
- 同批的其他标签（只看了 `rounds/r00N.json` 简表，没有复现材料，没有定位）：
  - `KNIGHTS_ELITE:结局:求解器自称胜真游戏负`（DRT-DEFECT-001-00581，同一场还有「真游戏已结束而内核未结束」）：可能与第 0.3 节同一机制有关（推断）。
  - `SCROLLS_OF_BITING_*:终局:relicCounters` 约 5 次、`PHROG_PARASITE_ELITE:终局:rngRun` 2 次：没有定位。

### 0.5 全量回归

- `cargo test --workspace --release -j 4`（`ccec086`）：**500 条通过、0 失败、1 条忽略**（实测）。本轮新增 4 条：双截棍、遗传算法、火箭拳、爪击各一条。

### 0.6 没验证的部分

- **没有跑宿主，没有真游戏对拍。** 所有「与真游戏一致」都是拿内核重放结果去比 p3all 当时记下的真游戏值：终局字段、失败步手牌、`executed`。真游戏一侧没有新的运行。
- 0201 的手牌一致，是在我手工改了一个选择下标之后得到的；`rust_ended_live_ongoing` 的两局只能说明「修后 Rust 也没打完」，不能说明敌人剩余生命与真游戏相同（真游戏没有记录）。
- 第 0.3 节只改了故障机器人的牌；其他角色的同类写法没改。
- 第 4 条没有复现，三条路径都没有验证。
- 这一轮的修复没有上云，也没有重跑恐惧模式或整局外壳。

标记说明：
- **实测**：从已有产物里统计出来的数，包括云上 p3all 的 `combats.jsonl`、`summary.json`，以及外壳存下的复现材料 `repro/*/{info,root,route,rust-last}.json`。
- **读码**：读内核 Rust 代码，或读主工作副本 `.local/decompiled/` 里的原版代码。原版代码只写类名与方法名，用自己的话转述。
- **推断**：由上面两类证据推出、还没有验证的结论。

数据：p3all 一共 247 局（`target/cloud/pull/lkq-full/inc5..8/p3all`），其中 64 场战斗对不上（实测，与设计方数的一致）。每条按 known-issues 的五个字段写，另加「拟修法」和「要先写的失败测试」。

## 1. 清单之外的新差异

### 1.1 遗传算法被 DampenPower 降级后，成长量按升级前计 card_on_downgrade（牌 / 能力）

- **Rust 位置**：
  - `sts2-content/src/cards/defect.rs`：`read_ga_increase`，读私有字段 `GeneticAlgorithm._increase`，没有这个字段时按 3 + 升级级数算。
  - `on_upgrade` 的 GeneticAlgorithm 分支：只在字段已存在时 +1。
  - `sts2-content/src/lib.rs`：`Sts2Content` 没有实现 `card_on_downgrade`，用的是默认空实现（`sts2-kernel/src/content_dispatch.rs`）。
  - 降级入口：`sts2-kernel/src/commands/card.rs` 的 `downgrade_unchecked_not_ending`。
- **Rust 值**：
  - 抓取器给升级过的遗传算法写入 `_increase = 4`（读码：`upstream/CombatSolver/src/Runtime/InCombatLiveStateCapturer.PrivateState.cs` 的 GeneticAlgorithm 分支，按 `DynamicVars["Increase"]` 写）。
  - 降级时这个字段不动，降级期间每打一次仍给 +4。
  - Dampen 移除、重新升级时，字段再 +1 变成 5，之后每打一次给 +5。
- **原版值**：
  - `CardModel.DowngradeInternal` 把这张牌的动态变量整组换回规范值，所以 Increase 回到 3。之后先按剩余升级级数重放 `OnUpgrade`，再调 `AfterDowngraded`，遗传算法在这里按 1 + IncreasedBlock 重算格挡。
  - `DampenPower.AfterApplied` 对战斗内所有升级过的牌调 `CardCmd.RemoveAllUpgrades`，`AfterRemoved` 再逐级 `CardCmd.Upgrade` 还原。
  - `GeneticAlgorithm.OnPlay` 用打出那张战斗副本当时的 Increase，同时给牌组版本加成长。
- **实测例子**（终局摘要逐字段，Rust / 真游戏）：

  | 局 / 战斗 | 字段 | Rust | 真游戏 | 差 |
  |---|---|---|---|---|
  | LKQ-DEFECT-0055 44-0-0（遗传算法+1，附魔 NIMBLE:2） | `_currentBlock` / `_increasedBlock` | 61 / 60 | 60 / 59 | +1 |
  | LKQ-DEFECT-0071 43-5-0（遗传算法+1） | 同上 | 21 / 20 | 20 / 19 | +1 |
  | LKQ-DEFECT-0039 41-4-0（遗传算法+1，附魔 SOULS_POWER:1） | 同上 | 103 / 102 | 95 / 94 | +8 |

  - KNIGHTS_ELITE 里牌组带遗传算法的战斗：升级过的 43 场里有 28 场对不上；没升级的 29 场，0 场对不上（实测）。
  - +1 = 降级期间打了一次（多给 1 点）。+8 = 降级期间与重新升级之后多次打出，每次多 1（推断）。
- **会不会改变战斗结果**：
  - 这一场：格挡数字差 1 到几点，影响很小。
  - 整局：牌组版本的永久成长被多记，后续每场开战格挡都偏高；抓取下一场时会从真游戏重新读入，所以误差不累积到下一场的求解。
  - 战斗内差几点格挡，可能改变边缘场次的结果（推断）。
- **拟修法**（补丁草稿 `01-downgrade-resets-dynamicvar-fields.patch`）：
  - 内容层实现 `card_on_downgrade`。对以私有字段镜像动态变量的牌删掉这些字段，让读取处回到「规范值 + 升级」的缺省值。
  - 第一步只做遗传算法（`_increase`）和爪击（`Claw._damage` / `_increase`）。原版降级同样会把爪击在战斗中累积的伤害清回规范值。
  - 第二步逐张核对缺省公式后，再加 KinglyPunch / Maul / Rampage / SovereignBlade / TheBall / Thrash / Whistle / Disintegration。
  - 存档属性（`_increasedBlock`、`_currentBlock`、`ShowOff._increasedAim` 等）不是动态变量，原版降级不动它们，这里也不动。
- **要先写的失败测试**：`sts2-content/tests/cards_defect.rs` 新增 `genetic_algorithm_increase_follows_dampen_downgrade_and_restore`。
  - 升级过、带 `_increase = 4` 的遗传算法，施加 Dampen 后打出：牌组版本 `_increasedBlock` 应 +3。修前是 +4。
  - 移除 Dampen 后：`_increase` 应为 4，或字段已删、走缺省 4。修前是 5。
  - 爪击照样补一条：Dampen 后伤害回到 3。
- **验证**：上面两条单元测试；用 p3all 留下的 KNIGHTS 复现材料（`repro/*-terminal` 的 root + route）重放，终局 deckFields 应一致；再加一次 KNIGHTS 场景的锁步对拍。
- **来源**：p3all 失配统计与复现材料，2026-12-03。

### 1.2 双截棍不计「打成攻击」的疯狂科学 relics/mod.rs Nunchaku（遗物）

- **Rust 位置**：`sts2-content/src/relics/mod.rs` 约第 559 行，`RelicId::Nunchaku` 的 `AfterCardPlayed`。它用 `state.fast_card_meta(content, c.id)?.card_type` 判断是不是攻击，这是静态元数据。
  - 同文件的钢笔尖 `BeforeCardPlayed` 用 `content.card_resolved_type`。
  - 快路径（`lib.rs` 的 `dispatch_after_card_played_*`）对疯狂科学单独解析了类型。
- **Rust 值**：疯狂科学（`MadScience._type = 1`，即原版的 Attack；`<Rider> = 2`，即 Violence）打出后，双截棍计数不加。
- **原版值**：`Nunchaku.AfterCardPlayed` 按 `cardPlay.Card.Type` 判断，疯狂科学的 `Type` 就是 TinkerTime 选定的类型（读码：`MadScience.Type` 与 `TinkerTime.RiderEffect`）。
- **实测**：只出现在 LKQ-DEFECT-0039 一局，SOUL_NEXUS 10 场、KNIGHTS 2 场、AEONGLASS 2 场、TEST_SUBJECT 1 场。
  - 对每个复现材料，按 root 里的牌柄统计 route 中各张牌的打出次数：**每场少计的次数 = 这场打出疯狂科学的次数，15 场全部吻合**（差 1 的 8 场各打 1 次；差 2 的 3 场各打 2 次；差 3 的 3 场各打 3 次；差 4 的 1 场打 4 次）。
  - 同一场里钢笔尖的计数对上了。例如 41-4-0：钢笔尖开战 5，打了 15 次攻击，Rust 终值 0 = (5 + 15) mod 10。这说明同一批打出里钢笔尖算到了疯狂科学，双截棍没有算到。
- **会不会改变战斗结果**：会。双截棍每计满 10 次给 1 点能量，计数少了，能量就会在错误的时机到账。
  - 同一局里 4 场「回放:live_rejected」中有 3 场是真游戏拒绝出牌、原因 `EnergyCostTooHigh`（真游戏能量 0、Rust 以为有能量）：0039 的 41-6-0、45-2-0、47-0-1，正是这个后果（推断，时间点吻合）。
  - 宿主随后重解，3 场最终都赢了。
- **拟修法**（补丁草稿 `02-nunchaku-resolved-type.patch`）：这一处改用 `content.card_resolved_type(state, cp.card)?`。
  - 合入前先确认两件事：静态元数据里疯狂科学的 `card_type` 是不是 Attack；以及这几场里双截棍走的是哪条分发路径。
  - 如果静态元数据是 Attack，本处改动就不是根因，要回头看快路径（推断：多半不是 Attack，否则数不会少）。
- **要先写的失败测试**：`relics_n_z.rs` 新增 `nunchaku_counts_mad_science_resolved_as_attack`。
  - 直接调 `relics::dispatch_hook` 的 AfterCardPlayed，断言计数 +1。
  - 再走一次正常打出，断言计数再 +1。
  - `_type = 2`（技能）时不加。
- **验证**：单元测试；用 0039 的 15 份复现材料重放，终局 relicCounters 应一致，3 场 live_rejected 应消失。
- **来源**：同上。

### 1.3 KNIGHTS_ELITE 的其余失配（回放映射失败 10、内核先结束 2、真游戏先结束 2、终局生命 2）（怪物 / 能力，待逐步对拍）

- **实测**：
  - 10 场 `live_map_fail` 的停止原因都是「真游戏手牌里没有 Rust 手牌第 k 张」。其中 6 场缺的那张牌在 Rust 侧带 `AFFLICTION.HEXED:2`（0159、0090、0101、0234、0246 ×2）；另外 4 场缺的是 BALL_LIGHTNING+1、UPROAR、SCAVENGE 等不带苦难的牌。
  - 两边的手牌从上一个回合边界起就不同。
  - `rust_ended_live_ongoing`：0071、0105。
  - 「真游戏已结束而内核未结束」：0210、0078。
  - 终局生命：0008 两个分支，内核 63 / 65，真游戏 67 / 69，内核多掉 4 点。
  - 这些都不涉及遗传算法和双截棍。
- **读码到的候选**（都是推断，没有逐步核对）：
  1. SpectralKnight 的 HexPower：给牌挂 Hexed，Hexed 的牌在 HexPower 存在期间带虚无。Rust 的对应位置：`powers/batch_a_m.rs` HexPower，`card_pile.rs` 的 `card_has_known_combat_keyword`（只看玩家身上有没有 HexPower），`hex_after_removed`。
     - 「缺 Hexed 牌」说明两边对这张牌回合末有没有被虚无消耗看法不同。可能原因：Hex 施加 / 移除的时机，或战斗中新进入牌堆的牌有没有被挂上 Hexed（原版 `Hexed.AfterCardEnteredCombat` 在没有 HexPower 时自清；Rust 在 `orbs_enchantments_afflictions.rs`）。
  2. 与 1.1 同一类：Dampen 降级后，其它以私有字段镜像动态变量的牌数值没回到规范值。打出的伤害偏高或偏低，可能导致敌人提前死或晚死，对应「内核先结束 / 真游戏先结束」两类。
  3. MagiKnight 的 Dampen 在施加者死亡后才移除并逐级还原。Rust 的 `dampen_after_removed_by_ext` 在「战斗正在结束」时不还原，原版 `AfterRemoved` 不看这个。这只影响终局牌组，不影响过程。
- **影响判断**：不确定。全部都在宿主重解后打赢了（实测 `live_won` 全为真）。
- **拟修法**：先用复现材料逐步对拍，拿到第一个分歧步，再定修法。各场的 root + route 都在 `target/cloud/pull/lkq-full/.../repro/` 下，可以用锁步宿主按 route 逐步重放、逐步比较手牌和敌人生命。不要先猜着改。
- **要先写的失败测试**：拿到第一个分歧步之后再写。
- **来源**：同上。

### 1.4 TUNNELER_WEAK 战斗中选牌随机数少消耗一次（rngRun）

- **实测**：LKQ-DEFECT-0174 22-1-0，`CombatCardSelection` Rust 19（+2）、真游戏 20（+3），只有 1 场。
- **影响判断**：大概率无影响于这一场，但会让后续战斗的选牌随机流错位；战斗开场时随机流会从真游戏重新抓取，所以影响止于这一场（推断）。
- **拟修法**：复现材料重放，找出哪张牌或哪个效果的随机选牌少抽了一次。优先级低。

### 1.5 恐惧模式小试点里的零星失配

- **实测**：每 600 局约 10 来场，标签是 relicCounters、终局 hp、live_map_fail。冒烟里见过 DRV-DEFECT-029 有 4 场 relicCounters。
- **待做**：这一轮没有拿到恐惧模式那边的复现材料，所以没有分类；建议恐惧模式批次开 repro 存档，下一轮按 1.1~1.3 的同一流程处理。

## 2. 回放失败 / 被拒之后宿主怎么处理（读码 + 实测）

读码依据：`tools/laplace-host/ShellCombat.cs` 的 `FightSegments` 与 `RustLockstepFuzzer` 注释。

- **发散的判定**，任一出现即算：
  - 路线动作映射不到真游戏（`live_map_fail`，例如真游戏手牌里没有这张牌）；
  - 真游戏拒绝这个动作（`live_rejected`，例如能量不够）；
  - 内核路线已经结束而真游戏战斗还在（`rust_ended_live_ongoing`）；
  - 路线放完了战斗还没结束（`route_unfinished`）。
- **发散之后**：
  1. 存一份复现材料（root、route、rust-last、info）。
  2. 等真游戏回到可操作状态，**从真游戏当前状态重新抓根、重新求解剩下的部分**，然后接着打。`resolves` +1，最多 `MaxResolves = 3` 次，超过就中止这一局（`abort`）。
  3. 日志里记 `回放:<状态>`，各段的 `replay` 字段也会写明。
- **这一场以谁为准**：一律以真游戏为准。胜负取 `live_outcome`，战后生命、金币、牌组取 `afterPostCombat` 和接下来的观测。Python 侧 `search/expand.py` 用的是 `solve_combat` 返回的观测（真游戏状态），内核的终局摘要只用于比对，不进入状态。
- **对整局有没有影响**：
  - 结果本身不会错，因为真游戏说了算。
  - 但重解从发散点起用的是新路线，比原计划好还是差都有可能。14 场里 13 场重解后打赢；只有 LKQ-DEFECT-0017 47-1-0（TEST_SUBJECT，`live_rejected`：FIGHT_THROUGH 能量不够）重解后输了（实测）。这一场是不是因为发散才输的，没法单独判定。
  - 束搜索的同场缓存：路线按段记根指纹，后面复用时逐段核对，不会误用发散前的计划。
  - 另外，「败局路线放完、战斗未结束」不算发散，会接着解，不计重解次数，最多 60 段。
- **数量**：p3all 这 14 场里，3 场是 1.2 的连带后果，10 场是 1.3 的 KNIGHTS，1 场（0017）原因待查。

## 3. known-issues「未修复」里规则侧剩下的几条

| 条目 | 结论 | 理由 |
|---|---|---|
| 回合开始的手牌选择看不到同回合 AfterSideTurnStart 新加的牌 | **值得做，但先补对拍场景** | 外壳现在默认 pause 选牌模式，和正式游戏次序一致，可以用真游戏回放验证了。修法是把 `run_after_player_turn_start` 里「先建选择请求」挪到 AfterSideTurnStart 与球的回合开始之后，中等工作量。先做一个 EntropyPower + Crossbow 的场景，确认分歧能复现 |
| 盗贼死亡时原版加回牌组 | **不值得**（先读码核实一件事） | 不影响战斗结果，外壳已经用 `returnedByThiefDeath` 补齐终局牌组。只需要核实 `RunState.AddCard` 会不会触发 LuckyFysh 一类「牌进牌组」的遗物：会的话金币会差，再修 |
| HeistPower 追回金币 | **不值得在内核修** | 属于战后段，由真游戏回放结算；求解器要计价的话是定价问题，另派 |
| 玩家死亡确认时的钩子顺序 | **不值得** | 只在败局已经确认之后才有差别 |
| PenNib 不经出牌的伤害在计数 9 时不加倍 | **可以顺手修**（小） | 没找到实战能走到的来源，主要影响预览；加一条单元测试，按原版条件放宽就行 |
| 生成牌通用入口不检查「进行中」 | **值得顺手修**（小） | 改动在 `add_generated_card_to_combat` 开头加一个返回；调用方多，要跑全量回归。实战只有战斗结束后的钩子会走到 |
| 抽牌洗牌选择近似（不当场等待） | **不值得这轮做** | 要给每个「抽牌后还有后续步骤」的效果加续行点，是大改；插桩统计 0 次 |

### 搜索侧条目（这轮不动手，只列影响和验证方法）

| 条目 | 改了可能影响多少 | 怎么验证 |
|---|---|---|
| 置换表规范哈希几处真合并 | 不确定。是真合并，后果比克隆上限那条重 | 先插桩统计「只差这些字段而被拒收」的局面对数，再按噪声底做 A/B（社区 64 根 + 恢复 61 根，评测口径 v2） |
| 排列克隆上限的顺序无关哈希有损 | 小：只决定束里留谁 | 收紧后按噪声底重量去重收益 |
| 复活救援缺失 / 复活计数恒为 0 | 只影响带复活来源的根（守门 23 根、社区 / 恢复各 6~7 根） | 先修计数，再在这些根上 A/B；注意评测口径 v2 本身按终局生命算 |
| 前 3 回合不加宽束 | 不确定，3 根生死题单改都仍输 | 语料整体 A/B，同时看耗时 |
| 永噬者流沙估值 | 只影响永噬者战，单根实测会改变结果 | 永噬者相关根上 A/B |
| 推演把能赢的局面压到中游（q003-o008） | 不确定 | 先查推演叶子分为什么偏低，再考虑分档截断 |
| 推演快路径费用先截本地 | 大概率无影响（只会少打牌） | 不改 |
| 记忆缓存命中不是结果中性 | 节点数差 0.01%~0.02% | 不改 |

## 4. 优先级表

| 条目 | 影响判断 | 工作量 | 需要的验证 |
|---|---|---|---|
| 1.2 双截棍不计疯狂科学 | 会改变能量时机；连带 3 场被拒 | 小（一行，先确认元数据） | 单元测试 + 0039 复现材料重放 |
| 1.1 降级不重置动态变量镜像字段（遗传算法 / 爪击） | 牌组成长多记、格挡偏高；28 场失配 | 小到中（第一步两张牌；第二步其余八张逐张核对） | 单元测试 + KNIGHTS 复现材料重放 + 锁步对拍 |
| 1.3 KNIGHTS 其余失配（Hex 虚无 / 数值） | 不确定；都在重解后打赢 | 中（先对拍定位） | 复现材料逐步对拍 → 单元测试 → 整局回放 |
| 3 生成牌入口不检查进行中 | 大概率无影响 | 小 | 单元测试 + 全量回归 |
| 3 PenNib 计数 9 的不经出牌伤害 | 大概率无影响 | 小 | 单元测试 |
| 3 回合开始选牌看不到新加的牌 | 不确定 | 中 | 新场景 + 真游戏回放（pause 模式） |
| 1.4 TUNNELER 选牌随机数 | 小 | 小到中 | 复现材料重放 |
| 3 盗贼加回牌组 / HeistPower / 死亡钩子顺序 / 抽牌洗牌近似 | 不影响或大改 | — | 不做（盗贼一条先读码核实 LuckyFysh） |

## 5. 没做 / 没验证

- 所有补丁都没有编译，也没有跑测试。
- 1.2 的修法依赖「疯狂科学的静态元数据不是 Attack」，这一点还没确认。
- 1.3 只给出了候选原因，没有逐步对拍。
- 恐惧模式的失配没有分类。
