# 分叉后第五轮修复：未分层私有字段差异分诊与 5 条遗留规则问题（2026-12-01）

分支 `fix/kernel-round5`，起点 `516f123`（主线，含第四轮修复与对拍器选牌映射）。范围：`docs/KNOWN-ISSUES.md`「未修复」里属于规则内核的条目（A），以及千场对拍里一直没人看的「未分层」差异（私有字段等，B）。没有改 `sts2-search`、`tools/lockstep-host/`、上游副本。

标注约定同前：「实测」是本轮运行的输出；「读码」是读两边源码确认的；「推断」是没有验证的判断。原版真值都用自己的话转述，不摘录源码。

## 结论

- **A 类**：PerfectFit 置顶次序、BeatDown 续打的目标次序已修；「带 Hexed 的牌丢外加关键词」定位为**降级（DampenPower）重建本地关键词时没并上「外加」**，与 Hexed 无关，连同 4 处 `CardCmd.ApplyKeyword` 不记「外加」一起修掉；`power_idx` 旧下标问题**系统排查后没有第二处**（只有第四轮已修的 Monologue）；出牌续行序号、AfterCardPlayed 选择时机仍需改续行帧或引擎，`is_in_progress` 置假时机**核实了原版行为**（只在动作边界判胜负），三条都留在未修复。
- **B 类**：千场的 88 类 3507 步全部归了类（27 组，总表见第 B 节）。静态筛选后 5 组无害（只给动画 / 音效用，或原版根本没有这个字段）；22 组有风险（字段或它对应的原版状态会被结算读取），逐组核对：**5 组是内核或导入口径的错，已修**（ArtOfWar、KnowledgeDemon 施加者、Fetch 阵营编码、ChainsOfBinding 导入计数、Decimillipede DEAD_MOVE 标志）；1 组就是 A1 / A2（本地关键词）；4 组是第四轮已修内核错的残影或前兆（Thrash、Monologue / Stretch、BladeSymphony、IronClub），1 组是第四轮已修的对拍器 H1 副本互换；10 组是等价表示或抓取口径（理由逐组写在总表后）；1 组（千场 1 步）没核实。步数最多的 15 类（落在 12 组里）全部核对完。
- **对拍（实测，同 5 批 458 场，修复前 = 选牌映射修好后的 `pm-*`）**：实质发散 0 → 0（选牌映射修好后本来就是 0）；映射发散 1 → 0（就是 A1 的 PerfectFit）；未分层差异 有未分层差异的步 1271 → 863，未分层类步数 1501 → 1016（类数 39 → 32，其中新出现 2 类是 Fetch 阵营编码改后不再被哨兵 0 掩盖，见 F12）。没有出现新的发散类别，胜负不一致 0。
- **`cargo test --workspace --release -j 4`**：380 条全过（主线 371，本轮新增 9 条）。
- **C# 老师路线回放**：63/64、宿主请求 61，与入库文件逐场逐字相同，不需要重新生成。

## 汇总

| # | 条目 | 结论 | 提交 | 测试 | 把握 |
|---|---|---|---|---|---|
| A1 | 洗牌时多张 PerfectFit 的置顶次序 | 内核错，已修 | `ea2c07f` | `potions_orbs_ench::perfect_fit_shuffle_order_follows_pre_shuffle_pile_order` | 读码 + 实测（复现包重放） |
| A2 | 带 Hexed 的牌离开手牌后丢了外加关键词 | 内核错（降级），已修 | `1a78f3d`、`f542cae` | `powers_a_m::dampen_downgrade_keeps_keywords_added_from_outside`、`powers_a_m::master_planner_sly_is_recorded_as_added_from_outside` | 实测（两个复现包定位 + 重放） |
| A3 | 钩子改动能力列表后用旧 `power_idx` | 系统排查，没有其余实例 | — | — | 读码 |
| A4 | BeatDown 停在选择上后续打的牌的目标次序 | 内核错，已修 | `e93f447` | `cards_colorless::beat_down_rolls_target_before_should_play_after_nested_choice` | 读码 + 构造实例 |
| A5a | 出牌续行的出牌序号 | 未修（要改续行帧，牵涉搜索打包器） | — | — | 读码 |
| A5b | AfterCardPlayed 钩子里选择的时机 | 未修（要改钩子分发） | — | — | 读码 |
| A5c | `is_in_progress` 置假的时机 | 原版行为已核实，未修（牵涉多条续行路径） | — | — | 读码 |
| B1 | ArtOfWar 重置能量时不清标志 | 内核错，已修 | `3cc6eb8` | `relics_a_m::art_of_war_clears_flags_on_energy_reset` | 读码 + 构造实例 |
| B2 | KnowledgeDemon 诅咒能力没有施加者 | 内核错，已修 | `c4f88de` | `monsters_act2::knowledge_demon_curse_power_applier_is_player` | 读码 + 复现包重放 |
| B3 | Fetch 阵营编码与抓取器不同 | 导入口径错，已修 | `e9828c6` | `cards_regent_necro::fetch_side_encoding_matches_capture_after_import` | 读码 + 构造实例 |
| B4 | ChainsOfBinding 本回合已束缚张数导入时丢失 | 导入口径错，已修 | `a996628` | `powers_a_m::chains_of_binding_import_counts_cards_afflicted_this_turn` | 读码 + 构造实例 |
| B5 | Decimillipede DEAD_MOVE 记为不可切换 | 值错（读取方已补偿），已修 | `b2aa615` | `monsters_act2::decimillipede_dead_move_can_transition_away` | 读码 + 复现包重放 |

每条测试都先在未修复的代码上跑过、确认失败（实测）。

## A 类逐条

### A1 PerfectFit 置顶次序（`ea2c07f`）
- **原版（读码）**：洗牌把弃牌堆与抽牌堆合起来随机排好后，问一遍「修改洗牌次序」的监听者。监听者按战斗里的固定遍历次序列出，牌按手牌、抽牌堆、弃牌堆、消耗堆、打出区各自的**当前**次序；洗牌这一刻牌还在原来的牌堆里。PerfectFit 每被问一次就把自己的牌挪到最前，所以最后被问到的那张在顶上。
- **Rust 原来**：按洗好之后的次序逐张问。
- **改法**：按「抽牌堆当前次序 → 弃牌堆当前次序」问（只有 PerfectFit 实现这个钩子，开战首洗它不动）。
- **验证**：测试轮换两张 PerfectFit 在弃牌堆里的先后，8 轮都要求弃牌堆里靠后的那张在顶上（修复前第 1 轮就失败）。复现包 `pm-hr-4026-b f147-s011` 重放后 `localKeywords` 差异消失（实测）。

### A2 「Hexed 牌丢外加关键词」（`1a78f3d`、`f542cae`）
- **定位（实测）**：两个复现包里的共同点不是 Hexed，而是这一步 MagiKnight 给玩家施加了 DampenPower。`f51-s011`：第 1 回合 MusicBox 复制出的 PhotonCut（带虚无）已在消耗堆，结束回合时 Dampen 去掉全部升级，Rust 里它的虚无没了；`f81-s007`：带 RoyallyApproved 的 Venerate（外加固有 + 保留）同样被降级后 Rust 本地关键词变空，「外加」集合还在。
- **原版（读码）**：去掉升级时，本地关键词重建为「规范关键词 ∪ 战斗中外加的 − 战斗中外减的」。另外，用 `CardCmd.ApplyKeyword` 加的关键词（非升级途中）同时记进「外加」。
- **Rust 原来**：降级直接回到规范关键词；CallOfTheVoidPower（虚无）、MasterPlannerPower（奇巧）、ChoicesParadox（保留）、MusicBox 复制品（虚无）只写本地、不记「外加」，所以就算降级改对，MusicBox 复制品仍会丢。
- **改法**：降级按原版重建；内核加 `card::apply_keyword`，上面 4 处改用它。GhostSeed、Necrobinder 两处本来就同时写了「外加」。
- **验证**：两个复现包重放后 `localKeywords` 差异都消失（f81 0 处差异；f51 只剩记账层的 `keywordsAddedFromOutside` / `floorAddedToDeck`，因为请求里的状态是修复前 Rust 自己连走出来的）。

### A3 旧 `power_idx`（核实不需要再改）
- 用脚本列出 `powers/batch_a_m.rs`、`batch_n_z.rs`、`powers/mod.rs` 里「同一能力臂内、出现在可能改动能力列表的命令之后」的 `power_idx`，共 70 处，逐个看：
  - 多数是同一能力的**另一个钩子臂**（如 ChainsOfBinding 的 AfterCardDrawn 之后的 BeforeCardPlayed 臂）、字段辅助函数的定义、或分发管线本身；
  - 分发入口对每个监听者都按能力句柄重新解析下标；`power::modify_amount` 也按句柄重新定位；`batch_n_z.rs` 一律按句柄读写；
  - 唯一「先调命令、再用下标写回」的是 AutomationPower（`gain_energy` 之后写计数），而 `gain_energy` 只调查询钩子、不增删能力，不会出错。
- 结论：除第四轮已修的 Monologue 外没有实例（读码）。没有构造实例。

### A4 BeatDown 续打的目标次序（`e93f447`）
- **原版（读码）**：已选定的几张牌逐张处理：先看战斗是否正在结束，目标为「任一敌人」时先随机取目标，再自动打出；不能打出 / ShouldPlay 的检查在自动打出里面，所以被拦下的牌也已经用掉一次目标随机数。
- **Rust 原来**：没停在选择上时逐张逻辑与原版相同；某张牌停在选择上后，剩余的牌交给通用的自动出牌续行，目标在拦截检查**之后**才取。
- **改法**：照灾厄的做法——剩余已选定的牌暂存在痛打自己的私有字段，返回「选完以续行步回到本牌」，回来后按原版逐张继续。没有改续行帧结构（搜索打包器逐字段编码这些帧）。
- **验证**：构造实例（弃牌堆一张头槌 + 两张被 ChainsOfBinding 拦下的束缚打击）：修复前目标随机数只走 1 次，修复后 3 次（与原版一致）；第三轮的「两张头槌」续打测试照常通过。

### A5 其余规则内核条目
- **出牌续行的出牌序号（未修）**：根治要给出牌续行帧加序号字段，搜索的打包器逐字段编码这个帧，本轮不碰 `sts2-search`。
- **AfterCardPlayed 钩子里的选择时机（未修）**：原版在钩子里当场等选择，后面的监听者等选择处理完才跑；Rust 的钩子分发不在监听者之间检查待选项，要改分发与续行，属于引擎改动。
- **`is_in_progress` 置假的时机（读码核实，未修）**：原版「战斗进行中」只在判胜负的安全点变假——每个游戏动作（整次出牌、用药）做完后、每个敌人行动后、回合开始的自动出牌阶段整体做完后；嵌套自动打出的牌收尾时**不**判。所以外层效果做完之前一直是「进行中但正在结束」。Rust 在嵌套收尾（效果深度 > 0 或自动出牌阶段）也判胜负，可能提前置假。改法是去掉嵌套收尾处的判定，但牵涉出牌、用药、敌方回合多条续行路径的提前返回，本轮只更新了已知问题里的原版行为描述。

## B 类：未分层私有字段差异分诊

### 做法
1. 用主目录 `cov-*`（千场，修复前内核）与 `wt-versus` 的 `pm-*`（第四轮内核 + 选牌映射）的 `summary.json` 汇总 `OtherClassSteps`：千场 88 类 3507 步（与对拍文档一致），`pm-*` 8 批 52 类 2503 步。
2. 每类取所有批次里的复现包（`repro/other/<类>/`，每批最多 1 个），读 diff 里 Rust 值与真游戏值、所在步的动作与实体。
3. 静态筛选：这个字段（或它在原版里对应的状态）有没有被卡牌 / 能力 / 遗物 / 怪物逻辑读来决定结算。只记账或只给动画、音效、界面用的归「无害」；会被读的归「有风险」。
4. 有风险的逐类核对：Rust 值错（内核错）、Rust 用别的等价表示、抓取口径（抓取器的派生值或哨兵值）、还是原版字段本来就是脏值。
5. 确认的内核错各一个提交（B1–B5，见汇总表）。

### 分诊总表

步数：「千场」是主目录 `cov-*` 全部批次；「修复前」是 `pm-*` 里与本轮重跑相同的 5 批（high-risk 4026 两批、sweep 7002 两批、synergy 4026）；「修复后」是本轮 `r5-*` 同 5 批。

| 组 | 字段 | 千场类数 | 千场步 | 修复前步 | 修复后步 | 筛选 | 结论 |
|---|---|---|---|---|---|---|---|
| F01 | PaelsEye 额外回合资格 | 1 | 457 | 209 | 209 | 有风险 | 等价表示（读之前必重算），不修 |
| F02 | ArtOfWar 上回合是否没打攻击 | 1 | 413 | 254 | 0 | 有风险 | 内核错（重置能量时不清标志），已修 `3cc6eb8` |
| F03 | 玩家能力的施加者 | 1 | 391 | 197 | 0 | 有风险 | 内核错（KnowledgeDemon 诅咒能力施加者为空），已修 `c4f88de`；千场另有 5 步是第四轮已修的 Stretch 列表错位 |
| F07 | 充能球原始引爆 / 被动值 | 2 | 337 | 133 | 133 | 有风险 | 等价：内核缺省即原版默认值 |
| F12 | Fetch 本回合完成记录 | 10 | 337 | 124 | 156 | 有风险 | 阵营编码与抓取器不同，导入口径错，已修 `e9828c6`；哨兵 vs 旧值等价 |
| F09 | 卡牌伤害私有字段（Thrash、KinglyPunch、Rampage、Claw） | 16 | 306 | 13 | 13 | 有风险 | 千场的 Thrash 是 K6 前兆（第四轮已修 `941d8fc`）；其余为缺省 vs 显式基础值，等价 |
| F04 | ChainsOfBinding 本回合已束缚张数 | 1 | 235 | 117 | 117 | 有风险 | 表示不同（内核按事件计数）；导入时没换算是口径错，已修 `a996628` |
| F08 | TwoTailedRat 起手招式下标 | 2 | 218 | 20 | 20 | 有风险 | 等价：同一个值放在私有 / 设定字段，读取两处都查 |
| F05 | CeremonialBeast 二阶段 / 犁被移除的眩晕 | 2 | 217 | 127 | 127 | 无害 | 原版只给动画与背景特效用，抓取器不导出，内核只写不读 |
| F17 | ToricToughness 存储格挡的数值类型 | 3 | 84 | 6 | 6 | 有风险 | 等价：读取兼容整数 / 小数 |
| F19 | 牌的本地关键词 | 8 | 78 | 50 | 0 | 有风险 | 内核错：降级丢外加关键词（A2，`1a78f3d`、`f542cae`）与 PerfectFit 次序（A1，`ea2c07f`） |
| F10 | 新生敌人柄号列表的次序 | 1 | 77 | 25 | 25 | 无害 | 规则不读；enemyHandles 次序一致 |
| F11 | ThievingHopper 悬停 | 1 | 67 | 26 | 26 | 无害 | 原版只给动画与音效用 |
| F14 | PenNib 攻击计数 | 2 | 61 | 53 | 53 | 有风险 | 等价：内核不取模、按 10 的倍数触发 |
| F13 | Bombardment 是否已重放 | 1 | 53 | 22 | 22 | 无害 | 原版没有这个字段（抓取器派生），内核不读 |
| F21 | 牌的费用 / 苦痛 / 附魔（含 Momentum 私有值） | 13 | 44 | 0 | 0 | 有风险 | 对拍器 H1 副本互换的连带（选牌映射 `b2fa115` 已修，第四轮后不再出现） |
| F15 | Tunneler 眩晕 | 1 | 34 | 9 | 9 | 无害 | 原版只给动画用 |
| F16 | AutomationPower 剩余张数 | 1 | 29 | 16 | 16 | 有风险 | 等价：缺省 10 |
| F18 | nextMoveCanTransitionAway（Decimillipede DEAD_MOVE） | 1 | 27 | 16 | 0 | 有风险 | 值错但读取方已补偿，照原版改，已修 `b2aa615` |
| F06 | Axebot 剩余库存（设定字段） | 1 | 12 | 82 | 82 | 有风险 | 等价：内核在设定字段多存一份重生传参，私有字段两边一致 |
| F23 | Monologue / Stretch 私有字段、amountOnTurnStart | 7 | 8 | 0 | 0 | 有风险 | 第四轮已修的 B2 / B3 |
| F20 | DampenPower 被降级牌表 | 1 | 8 | 0 | 0 | 有风险 | 等价：集合相同、字典次序不同 |
| F22 | 敌人累计失血、enemyHandles、removedHandles | 5 | 8 | 0 | 0 | 有风险 | K6（Thrash 伤害偏低少打死一个敌人）的后果，第四轮已修 |
| F25 | cardsGeneratedThisCombat、cardsDrawnThisCombat | 2 | 2 | 0 | 0 | 有风险 | K8（BladeSymphony）与 B1（IronClub）的后果，第四轮已修 |
| F24 | HistoryCourse 上次 / 上上次攻击 | 2 | 2 | 2 | 2 | 有风险 | 抓取口径：那张牌已离开战斗牌堆，内核柄号解析不到位置；语义一致 |
| F27 | CacophonyPower 剩余张数 | 1 | 1 | 0 | 0 | 有风险 | 等价：缺省 33 |
| F26 | zeroCostAttacksStartedThisTurn | 1 | 1 | 0 | 0 | 有风险 | 未核实（千场 1 步，批次没重跑） |
| 合计 | | 88 | 3507 | 1501（39 类） | 1016（32 类） | | |

<details><summary>全部类与所属组（千场 / 修复前 / 修复后步数）</summary>

| 类 | 组 | 千场 | 修复前 | 修复后 |
|---|---|---|---|---|
| `relics[*].privateFields.PaelsEye._eligibleForExtraTurn` | F01 | 457 | 209 | 209 |
| `relics[*].privateFields.ArtOfWar._previousTurnHadNoAttack` | F02 | 413 | 254 | 0 |
| `creatures.player.powers[*].applierCreatureHandle` | F03 | 391 | 197 | 0 |
| `creatures.player.powers[*].privateFields.ChainsOfBindingPower._cardsAfflictedThisTurn` | F04 | 235 | 117 | 117 |
| `creatures.*.monster.privateFields.CeremonialBeast._isInSecondPhase` | F05 | 196 | 117 | 117 |
| `player.orbs[*].rawEvokeValue` | F07 | 173 | 69 | 69 |
| `player.orbs[*].rawPassiveValue` | F07 | 164 | 64 | 64 |
| `creatures.*.monster.privateFields.TwoTailedRat._starterMoveIndex` | F08 | 109 | 10 | 10 |
| `creatures.*.monster.setupFields.TwoTailedRat._starterMoveIndex` | F08 | 109 | 10 | 10 |
| `player.discard[*].privateFields.Thrash._damage.decimalValue` | F09 | 91 | 0 | 0 |
| `spawnedEnemyHandles[*]` | F10 | 77 | 25 | 25 |
| `creatures.*.monster.privateFields.ThievingHopper._isHovering` | F11 | 67 | 26 | 26 |
| `player.draw[*].privateFields.Fetch._finishedRound.intValue` | F12 | 58 | 28 | 28 |
| `player.draw[*].privateFields.Fetch._finishedTurnNumbers` | F12 | 58 | 28 | 28 |
| `player.exhaust[*].privateFields.Bombardment._hasReplayed` | F13 | 53 | 22 | 22 |
| `player.discard[*].privateFields.Fetch._finishedRound.intValue` | F12 | 52 | 10 | 10 |
| `player.discard[*].privateFields.Fetch._finishedTurnNumbers` | F12 | 52 | 10 | 10 |
| `player.exhaust[*].privateFields.Thrash._damage.decimalValue` | F09 | 51 | 0 | 0 |
| `player.discard[*].privateFields.Fetch._finishedSide` | F12 | 50 | 20 | 10 |
| `player.draw[*].privateFields.Thrash._damage.decimalValue` | F09 | 50 | 0 | 0 |
| `relics[*].privateFields.PenNib._attacksPlayed.intValue` | F14 | 36 | 32 | 32 |
| `creatures.*.monster.privateFields.Tunneler._isStunned` | F15 | 34 | 9 | 9 |
| `creatures.player.powers[*].privateFields.AutomationPower._cardsLeft` | F16 | 29 | 16 | 16 |
| `creatures.player.powers[*].privateFields.ToricToughnessPower.<StoredBlock>k__BackingField.decimalValue` | F17 | 28 | 2 | 2 |
| `creatures.player.powers[*].privateFields.ToricToughnessPower.<StoredBlock>k__BackingField.intValue` | F17 | 28 | 2 | 2 |
| `creatures.player.powers[*].privateFields.ToricToughnessPower.<StoredBlock>k__BackingField.kind` | F17 | 28 | 2 | 2 |
| `creatures.*.monster.nextMoveCanTransitionAway` | F18 | 27 | 16 | 0 |
| `player.hand[*].privateFields.Fetch._finishedRound.intValue` | F12 | 27 | 14 | 14 |
| `player.hand[*].privateFields.Fetch._finishedTurnNumbers` | F12 | 27 | 14 | 14 |
| `player.hand[*].privateFields.Thrash._damage.decimalValue` | F09 | 27 | 0 | 0 |
| `relics[*].privateFields.PenNib._attacksPlayed` | F14 | 25 | 21 | 21 |
| `player.discard[*].privateFields.Claw._increase` | F09 | 22 | 0 | 0 |
| `creatures.*.monster.privateFields.CeremonialBeast._isStunnedByPlowRemoval` | F05 | 21 | 10 | 10 |
| `player.exhaust[*].localKeywords` | F19 | 18 | 18 | 0 |
| `player.exhaust[*].localKeywords[*]` | F19 | 18 | 18 | 0 |
| `player.discard[*].privateFields.KinglyPunch._damage` | F09 | 14 | 0 | 0 |
| `creatures.*.monster.setupFields.Axebot._stockAmount` | F06 | 12 | 82 | 82 |
| `player.draw[*].privateFields.KinglyPunch._damage` | F09 | 12 | 0 | 0 |
| `player.draw[*].privateFields.Rampage._damage` | F09 | 11 | 11 | 11 |
| `player.draw[*].localKeywords` | F19 | 10 | 4 | 0 |
| `player.draw[*].localKeywords[*]` | F19 | 10 | 4 | 0 |
| `player.hand[*].localKeywords` | F19 | 8 | 3 | 0 |
| `player.hand[*].localKeywords[*]` | F19 | 8 | 3 | 0 |
| `creatures.player.powers[*].privateFields.DampenPower._downgraded.cardIntMapValue[*].cardHandle` | F20 | 8 | 0 | 0 |
| `player.draw[*].baseEnergyCost` | F21 | 8 | 0 | 0 |
| `player.draw[*].canonicalBaseEnergyCost` | F21 | 8 | 0 | 0 |
| `player.draw[*].privateFields.Fetch._finishedRound` | F12 | 8 | 0 | 0 |
| `player.draw[*].privateFields.Thrash._damage` | F09 | 7 | 0 | 0 |
| `player.hand[*].privateFields.Claw._damage` | F09 | 6 | 0 | 0 |
| `player.hand[*].privateFields.Claw._increase` | F09 | 6 | 0 | 0 |
| `player.draw[*].affliction` | F21 | 5 | 0 | 0 |
| `creatures.*.cumulativeHpLost` | F22 | 4 | 0 | 0 |
| `player.hand[*].baseEnergyCost` | F21 | 4 | 0 | 0 |
| `player.hand[*].canonicalBaseEnergyCost` | F21 | 4 | 0 | 0 |
| `player.hand[*].enchantment` | F21 | 4 | 0 | 0 |
| `player.hand[*].privateFields.Fetch._finishedRound` | F12 | 4 | 0 | 0 |
| `player.hand[*].privateFields.Rampage._damage` | F09 | 3 | 2 | 2 |
| `player.discard[*].localKeywords` | F19 | 3 | 0 | 0 |
| `player.discard[*].localKeywords[*]` | F19 | 3 | 0 | 0 |
| `player.draw[*].enchantment` | F21 | 3 | 0 | 0 |
| `player.hand[*].privateFields.Thrash._damage` | F09 | 3 | 0 | 0 |
| `creatures.player.powers[*].privateFields.MonologuePower._strengthApplied.decimalValue` | F23 | 2 | 0 | 0 |
| `player.hand[*].affliction` | F21 | 2 | 0 | 0 |
| `player.hand[*].affliction.afflictionId` | F21 | 2 | 0 | 0 |
| `relics[*].privateFields.HistoryCourse._lastAttack.intValue` | F24 | 1 | 1 | 1 |
| `relics[*].privateFields.HistoryCourse._previousAttack.intValue` | F24 | 1 | 1 | 1 |
| `creatures.player.powers[*].amountOnTurnStart` | F23 | 1 | 0 | 0 |
| `creatures.player.powers[*].privateFields.CacophonyPower._cardsLeft` | F27 | 1 | 0 | 0 |
| `creatures.player.powers[*].privateFields.MonologuePower._strengthApplied` | F23 | 1 | 0 | 0 |
| `creatures.player.powers[*].privateFields.StretchPower._active` | F23 | 1 | 0 | 0 |
| `creatures.player.powers[*].privateFields.StretchPower._amountWhenCardStarted` | F23 | 1 | 0 | 0 |
| `creatures.player.powers[*].privateFields.StretchPower._gaveBonusBlock` | F23 | 1 | 0 | 0 |
| `creatures.player.powers[*].privateFields.StretchPower._playOrdinal` | F23 | 1 | 0 | 0 |
| `enemyHandles` | F22 | 1 | 0 | 0 |
| `enemyHandles[*]` | F22 | 1 | 0 | 0 |
| `player.counters.cardsDrawnThisCombat` | F25 | 1 | 0 | 0 |
| `player.counters.cardsGeneratedThisCombat` | F25 | 1 | 0 | 0 |
| `player.counters.zeroCostAttacksStartedThisTurn` | F26 | 1 | 0 | 0 |
| `player.discard[*].affliction` | F21 | 1 | 0 | 0 |
| `player.discard[*].enchantment` | F21 | 1 | 0 | 0 |
| `player.discard[*].privateFields.Thrash._damage` | F09 | 1 | 0 | 0 |
| `player.draw[*].privateFields.Claw._increase` | F09 | 1 | 0 | 0 |
| `player.hand[*].enchantment.enchantmentId` | F21 | 1 | 0 | 0 |
| `player.hand[*].enchantment.privateFields.Momentum._extraDamage` | F21 | 1 | 0 | 0 |
| `player.hand[*].privateFields.Fetch._finishedSide` | F12 | 1 | 0 | 14 |
| `player.hand[*].privateFields.KinglyPunch._damage` | F09 | 1 | 0 | 0 |
| `removedHandles` | F22 | 1 | 0 | 0 |
| `removedHandles[*]` | F22 | 1 | 0 | 0 |
| `player.draw[*].privateFields.Fetch._finishedSide` | F12 | 0 | 0 | 28 |

</details>

说明：
- **等价的理由**（逐组）：
  - F01 PaelsEye：Rust 的 `_eligibleForExtraTurn` 是「本回合结束时满足额外回合条件」，在本方回合「提前结束前」的钩子里按原版条件（没用过、上回合在场、本回合没有手动打出过牌、WhisperingEarring 第 1 回合例外）每次重算，紧接着同一回合结束流程里的「是否提前额外回合」才读它（引擎里两者的先后与原版相同）；抓取器导出的是「没用过 ∧ 上回合在场」。导入的值在被读之前一定被重算（读码）。
  - F06 Axebot：真游戏重生的 Axebot 在私有字段里有 `_stockAmount`（抓取器放在私有字段），Rust 两处都存：私有字段与真游戏一致，设定字段是重生时传参用的副本。读取方先看设定字段、再看私有字段，值相同（实测复现包）。
  - F07 充能球：Rust 缺省（None）表示原版默认值（DarkOrb 引爆 6、GlassOrb 被动 4），所有读取点都按这个缺省取值；抓取器总是写出具体值。
  - F08 TwoTailedRat：同一个值（-1）Rust 放私有字段、抓取器放设定字段，读取函数两处都查。
  - F09 卡牌伤害字段：真游戏总是导出动态变量的当前值，Rust 只在改过后才写，缺省取值与原版基础值（含升级）一致。千场里的大部分 `Thrash._damage` 是第四轮修掉的 K6 的前兆（第四轮后只剩缺省 vs 显式基础值）。
  - F12 Fetch：阵营编码已修（B3）；剩下的是抓取器在「不是本回合」时导出哨兵（回合 -1、阵营 0、空数组），Rust 保留上次的记录，判定只看是否等于当前回合，等价。修好编码后 Rust 保留的阵营由 0 变成 1，原来被哨兵 0 碰巧掩盖的 `_finishedSide` 在手牌、抽牌堆里相对修复前各多出一类（实测 14 + 28 步，与 `_finishedRound` 是同一批步，不增加有差异的步；弃牌堆那一类原来就有）。
  - F14 PenNib：Rust 不对计数取模，按「计数是 10 的倍数」触发；原版取模、按「等于 0」触发，导入的取模值继续累加后触发时机相同。
  - F16 / F27 AutomationPower、CacophonyPower：Rust 缺省为原版初值（10、33）。
  - F17 ToricToughness：同一数值，Rust 存小数、抓取器存整数，读取兼容两种。
  - F20 DampenPower：被降级牌的集合两边相同，只是字典次序不同，另有正在打出的那张在 Rust 里按柄号解析不到位置；恢复升级不看次序。
  - F24 HistoryCourse：两边都是「上次 = 上上次 = 同一张、回合 3 / 2」，那张牌已离开战斗牌堆，Rust 的柄号对拍器解析不到位置（只有 1 场 1 步）。
- **抓取口径**：F04 ChainsOfBinding 的计数抓取器按「本回合该生物身上所有苦痛记录」数，原版只数束缚；本轮导入换算照抓取器的字段补事件（单一束缚来源时两者相同）。
- **没核实的**：F26 `zeroCostAttacksStartedThisTurn`（千场 1 步，`cov-all-7003 f53 s6`，打出 Uproar 后 Rust 3、真游戏 2），所在批次本轮没有重跑，读码两边口径相同（本回合开始打出、类型为攻击、能量值为 0），没找到差在哪；FeralPower 会读它。没有记进已知问题。

## 对拍前后（实测）

`tools/lockstep-host/cov_batches.sh target/coverage/batches-r5.txt`（`--anchor fight --max-turns 30`，经 `run.sh`，串行，每批墙钟上限 1200 秒），`sts2` 为本工作副本 `target/release/sts2`（本轮全部修复）。对拍器为本工作副本 `tools/lockstep-host/`（与 `wt-versus` 的选牌映射版相同，未改）。

| 批次 | 场 | 步（前 / 后） | 比较 | 跳过 | 实质发散 | 映射发散 | 有发散的场 | 胜负不一致 | 有未分层差异的步 | 未分层类数 | 未分层类步数 |
|---|---|---|---|---|---|---|---|---|---|---|---|
| hr-4026-a | 100 | 3011 / 3011 | 2909 / 2909 | 2 / 2 | 0 → 0 | 0 → 0 | 0 → 0 | 0 → 0 | 547 → 355 | 33 → 26 | 663 → 457 |
| hr-4026-b | 100 | 2263 / 2263 | 2159 / 2159 | 5 / 5 | 0 → 0 | 1 → 0 | 1 → 0 | 0 → 0 | 243 → 154 | 16 → 10 | 278 → 159 |
| sweep-7002-a | 100 | 2551 / 2551 | 2453 / 2453 | 0 / 0 | 0 → 0 | 0 → 0 | 0 → 0 | 0 → 0 | 223 → 161 | 17 → 14 | 259 → 165 |
| sweep-7002-b | 100 | 2609 / 2609 | 2509 / 2509 | 0 / 0 | 0 → 0 | 0 → 0 | 0 → 0 | 0 → 0 | 224 → 176 | 23 → 23 | 267 → 218 |
| syn-4026 | 58 | 1154 / 1154 | 1095 / 1095 | 2 / 2 | 0 → 0 | 0 → 0 | 0 → 0 | 0 → 0 | 34 → 17 | 4 → 3 | 34 → 17 |
| **合计** | 458 | 11588 / 11588 | 11125 / 11125 | 9 / 9 | **0 → 0** | 1 → 0 | 1 → 0 | 0 → 0 | 1271 → 863 | — | 1501 → 1016 |

- 「映射」发散：修复前 1 次就是 A1 的 PerfectFit（`pm-hr-4026-b f147 s13`），修复后 0（`r5-hr-4026-b f147` 全程无发散）。
- 跳过的步与修复前相同，全部是抓取器不支持的星费表示（NotYet、Slimed）与 FatGremlin 怪物状态。
- 每批的存档目录（4921 项）、mods 目录（503 项）、CombatSolver/Sentry 目录（74 项）前后清单都无差异；每批前 `pgrep -x SlayTheSpire2` 无游戏进程；宿主 RSS 峰值 233–244 MB。

## 测试与 C# 老师路线

- `cargo test --workspace --release -j 4`：**380 条全过**（主线 371 + 本轮 9 条）。
- 老师路线：`python3 -I tools/csharp_teacher.py --run <wt-versus>/target/lockstep/teacher-t30 --work-dir target/r5/teacher convert -o target/r5/teacher-replay.json`：根状态 63/64、宿主请求 61，与入库的 `corpus/restored/teacher-csharp.json` 逐场比较 64 场全部相同（没有选择下标变化），不需要重新生成。

## 新记入「未修复」的条目

1. Decimillipede 段死亡时切到 DEAD_MOVE 不检查当前下一招能否切换（读码，大概率无影响）。
2. `is_in_progress` 置假时机的条目改写为核实后的原版行为（仍未修）。

## 没做完的与最不确定的

- **A5 三条**都没修（见上）。
- **F26** 没归因（1 步，批次没重跑）。
- **B1 ArtOfWar** 的行为差异只在「敌方回合里打出攻击」时出现，测试是直接调遗物钩子构造的，没找到真实对局里会这样打出攻击的组合；改法同时改了字段缺省（缺省改为「上回合没打攻击」，对应原版初值），从旧的 Rust 导出文件导入不带这个字段的状态时行为以新缺省为准。
- **B4** 只补事件，没有让内核在导出时也写出 `_cardsAfflictedThisTurn`，所以连走对拍里这一类差异仍在（表示不同）。
- **A4** 的暂存字段在停在选择上期间留在痛打的私有字段里；停在选择上的状态按约定不导出，搜索的哈希会把它当作牌的私有字段（与其他私有字段一样处理），没有单独验证搜索侧。
- 等价判断里 F01 依赖「提前结束前钩子总在是否额外回合之前、且同一流程」这一引擎顺序，读码确认，没有构造反例。

## 结果目录与复现

- 对拍：`target/lockstep/r5-{hr-4026-a,hr-4026-b,sweep-7002-a,sweep-7002-b,syn-4026}/`，清单 `target/coverage/batches-r5.txt`，批次日志 `target/coverage/batches-r5.log`。
- 老师路线回放：`target/r5/teacher-replay.json`。

```bash
dotnet build tools/lockstep-host/LockstepHost.csproj -c Release
cargo build --release -j 4 -p sts2-cli
tools/lockstep-host/cov_batches.sh target/coverage/batches-r5.txt
```

清单 `target/coverage/batches-r5.txt`：

```
r5-hr-4026-a 4026 high-risk 200 0 100
r5-hr-4026-b 4026 high-risk 200 100 100
r5-sweep-7002-a 7002 sweep 200 0 100
r5-sweep-7002-b 7002 sweep 200 100 100
r5-syn-4026 4026 synergy 58 0 58
```
