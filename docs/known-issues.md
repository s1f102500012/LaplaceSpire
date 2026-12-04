# 已知问题：内核与原版不一致

只收录逐条读过两边源码、确认 Rust 的数值或行为与《杀戮尖塔 2》v0.114.0 原版不同的条目（行为类条目的「Rust 值」「原版值」两栏写的是行为）。按约定，与真游戏对拍完成、正式分叉之前只记录不修。等价写法、脚本误报不在这里，见对应的审计文档。

追加规则：每条一个三级标题「实体中文名 EnglishName（类别）」，下面固定五个字段；新条目加在文件末尾，在「来源」里写明是哪次审计或哪个报告发现的。

影响判断取值：`会改变战斗结果` / `大概率无影响` / `不确定`，并写依据。

---

### 搜索侧部分剪枝仍用未检查的「正在结束」判断 por.rs collect_combat_hook_listeners（搜索）

- **Rust 位置**：`sts2-search/src/por.rs:59` 调 `hooks::collect_combat_hook_listeners`（内部用不问钩子的 `is_over_or_ending`）
- **Rust 值**：主要敌人全死但有阻止结束的能力时，部分序约简把监听者集合当成空
- **原版值**：不是规则问题；原版 `Hook.IterateCombatHookListeners` 按 `IsOverOrEnding`（问钩子）
- **影响判断**：大概率无影响，只影响搜索的部分序约简在这一窗口里怎样判断动作独立；第三轮规则侧已全部改为检查版本（6c6174d）
- **来源**：第三轮修复「正在结束」判断时读码，2026-11-30

### 现任解分桶表与认证剪枝函数是死代码，统计口径含恒零项（搜索）

- **Rust 位置**：`sts2-search/src/pruning.rs:583-632`（`PrimaryIncumbentTable`）、802-869（`is_pruned_by_certified_incumbent`，无调用者）、557-565（`max_possible_healing_credit`，只被前者调用）；`coordinator.rs:9600`（`let _ = select_early_turn_continuation_incumbent(...)`）、9816-9817（统计相加）
- **Rust 值**：表只写不读，`branches_pruned` 恒为 0；`closureHealingCertified` 为真不代表剪枝生效（还要过 `has_any_heal_or_unknown_generation` 等门槛）
- **原版值**：不是原版行为问题
- **影响判断**：大概率无影响（不改结果），但会误导分析：社区 64 场里 11 场两证都成立，实际只有 6 场在剪（实测）
- **来源**：现任解剪枝分析，2026-11-30

### 永噬者的流沙估值与上游 C# 不同 sandpit_bonus（搜索）

- **Rust 位置**：`sts2-search/src/eval.rs` 束排名分里的 `sandpit_bonus`（`compute_beam_rank_score_with_centi` 非终局分支）
- **Rust 值**：每剩一回合流沙 +3 万分（封顶 6 回合）；只在剩 ≤1 回合且敌人总血 > 60 时 −14 万
- **原版值**：不是原版规则问题；上游现行 C#（`HotEvaluator.cs` 约 1749–1761 行）在敌人总血 > 40 时每回合 +6 万，剩 ≤1 / 2 / 3 回合分别 −120 万 / −45 万 / −15 万，另把流沙回合数计入铺场与投入
- **影响判断**：会改变搜索结果。实测（临时改成 C# 写法、未提交）：恢复语料 `q001-q01`（永噬者）原代码三级全输，改后第 2 级就赢 75 血，与 C# 在第 2 级得到结果一致；现在由败局救援赢下，不依赖这一处。只影响永噬者战，没有在语料上整体评估
- **来源**：丢路审计，2026-11-30；见 `docs/search/lost-roots.md` 2.1

### 败局缺少上游的「复活救援」（搜索）

- **Rust 位置**：`sts2-search/src/eval.rs` 束排名分（复活一律 −5 亿）、`sts2-search/src/pruning.rs` 生存小生境 `cmp_survival`（复活次数排第一）、`coordinator.rs` 自适应分级（第 3 级只有一档）
- **Rust 值**：任何模式下复活（蜥蜴尾巴、瓶装妖精）都按 5 亿分惩罚；没有「没赢时放宽复活」的级
- **原版值**：不是原版规则问题；上游现行 C# 在第 2 级没赢时的第 3a（Offense）/ 3b（DesperateRescue，W384、最多 65 万节点）级打开 `allowDeathSaveRescue`：这两种模式复活惩罚只有 150 万，保留时生存排序把复活次数排到生命之后、不跨复活次数做帕累托支配（`HotSearchCoordinator.cs` 约 890–960 行，`HotEvaluator.cs` 约 1075–1110 行，`HotBeamRetention.cs` 约 60 行）
- **影响判断**：不确定。恢复语料 `q012-o051` 的 C# 路线就是「吃血到 2、靠蜥蜴尾巴复活后打赢」；单把 Offense 的复活惩罚改成 150 万（临时、未提交）结果与节点数完全不变，因为这条路线在复活之前（2 血时）就被生命项压掉了。其余部分没有移植，没有实测
- **来源**：丢路审计，2026-11-30；见 `docs/search/lost-roots.md` 2.2、第 6 节

### 前 3 回合不加宽束（搜索）

- **Rust 位置**：`sts2-search/src/coordinator.rs` `run_beam_pass_with_resources_inner` 回合内与回合边界截断（宽度恒为本趟束宽）
- **Rust 值**：每回合同宽
- **原版值**：不是原版规则问题；上游现行 C# 在第 0–2 回合层、还没有「干净胜利」时，回合内宽 ×1.25、回合边界宽 ×1.5（上限 640，`HotSearchCoordinator.cs` 约 1229–1232、1620–1624、1789 行，`KeepEarlyBeamWidth`）
- **影响判断**：不确定。三根生死题上单加这一条（临时、未提交）全都仍输；没有在语料上评估
- **来源**：丢路审计，2026-11-30；见 `docs/search/lost-roots.md` 第 3 节

### 推演把能赢的局面压到中游 q003-o008 第 3 回合（搜索，待查）

- **Rust 位置**：`sts2-search/src/rollout.rs` 回合边界推演（`evaluate_turn_boundary_rollouts_into`），混分 0.35 × 束排名分 + 0.65 × 推演分
- **Rust 值**：恢复语料 `q003-o008`（帝王蟹）C# 路线第 3 回合开头的局面束排名分 −323 万（不差），推演分 −402 万，混分后在回合边界最终截断排 349/640 被丢；放宽短名单到 6W 后仍被推演分压下去
- **原版值**：不是原版规则问题；C# 的推演叶子分档截断（进行中截到 [−5000 万, 1 亿]，见 `docs/search/eval-inventory.md` 4.2），Rust 不截
- **影响判断**：不确定，推演为什么看坏这个局面没有查
- **来源**：丢路审计，2026-11-30；见 `docs/search/lost-roots.md` 2.3

### 复活次数与复活回血在搜索里恒为 0，复活惩罚从不生效 evaluate_fast（搜索）

- **Rust 位置**：`sts2-search/src/eval.rs` `evaluate_fast` 构造 `FastEvalSummary` 时写死 `death_save_use_count: 0`、`death_save_hp_restored: 0`；全仓没有别处给这两个字段赋非零值（`grep` 核对）。读它们的地方都随之失效：束排名分里每次复活 −5 亿（`beam_rank_score_impl` 三个分支）、`compute_net_persistent_hp_delta_centi` 里「复活回血从生命项扣掉、再加溢价」、终选比较器（`cmp_eval_cand`、`is_better_run_output_with_policy`）与 `RouteQuality::compare` 里「复活次数少者优先」、第 1 级收工与第 3 级触发里的 `death_save_use_count == 0`、生存小生境的复活次数键
- **Rust 值**：瓶中精灵 / 蜥蜴尾巴救回的生命按真实生命计，用了复活的路线与没用的路线只按终局生命比较
- **原版值**：不是原版规则问题；上游 C# 的 `HotEvalSummary.DeathSaveUseCount` / `DeathSaveHpRestored` 有实际计数，惩罚与扣回血按设计生效（读码，没有在 C# 侧逐步核对计数）
- **影响判断**：不确定。只影响开战带复活来源的根（守门语料 23 根、社区 / 恢复各 6–7 根）；评测口径 v2 本来就按终局生命算，所以现状下求解器目标与 v2 反而一致，但与 C# 的求解目标不同
- **与既有文档的出入**：`docs/search/lost-roots.md` 2.2 写「Rust 的束排名分对复活计 5 亿分的惩罚、且复活回的血从生命项里扣掉（与 C# 相同，读码）」，按上面的读码这在 Rust 里不成立；那里「把 Offense 的复活惩罚改成 150 万结果不变」的实验因此也是空操作（惩罚本来就乘 0），本条上面的「败局缺少上游的复活救援」里同一句同理
- **来源**：打分单点对照第 5 项读码，2026-12-01；见 `docs/search/eval-single-point.md`。这次不修；第 5 项「复活计入有效血量」的口径建立在这个现状之上

### 排列克隆上限用的顺序无关哈希有三处有损 hash_order_free_key（搜索）

- **Rust 位置**：`sts2-search/src/packer.rs` `hash_order_free_key`（弃牌堆 / 消耗堆 / 打出区逐张算规范键后排序，约 6611-6634、6776-6820；每个生物的能力列表当多重集，约 6930-6941）；克隆上限的调用处 `pruning.rs` 约 1216-1274
- **Rust 值**：把这三样的次序都忽略，认成同一局面只留 1 份进入挑选
- **实际情况**（读码，未运行验证；原版的结算同样依赖这些次序，不是内核错）：
  - 能力列表按施加次序追加、钩子按列表次序触发；同一时点触发且效果互相影响的两个能力（例：Inferno 与 Crimson Mantle 都在回合开始触发，再加 Juggernaut 或带反伤的敌人）换施加次序结算不同；
  - 洗牌先把「弃牌堆当前次序 + 抽牌堆」拼起来再排序后洗，排序键不含外加关键词、临时标志、牌的私有字段等；弃牌堆里有两张排序键相同而规范键不同的牌（例：两张同级防御，其中一张被加了保留）时，它们的先后决定洗牌后的位置；
  - 消耗堆里带钩子的牌（Bombardment、HowlFromBeyond 等）按堆次序触发。
- **影响判断**：小。它只决定束里留谁，不会让结算出错；被筛掉的局面只在束满时才真的丢；绝大多数被并掉的局面确实等价。「本回合出牌历史」类隐含状态（26 个出牌计数器、各私有字段、出牌序号、随机数流）全部进了哈希，没有找到漏项。
- **建议的收紧**（未做）：玩家身上的能力按次序哈希（或只把纯计数 / 纯修饰的能力当多重集）；弃牌堆按（id、升级、附魔 id、苦难 id、重放次数）分组，组内规范键都相同才当多重集，否则该组按次序；消耗堆 / 弃牌堆里带钩子的牌的子序列按次序。收紧后要按噪声底的判定规则重新量一次，确认去重的收益不掉。
- **来源**：外部评审建议的完整性核对，纯读码，2026-12-01

### 置换表用的规范哈希疑似有几处真合并 hash_canonical_key（搜索，待核实）

- **第六轮更新**：其中「`pending` 只进是否存在」已改（9d4d377）：停在选择上时待选项与续行帧的完整编码混进规范键与规范哈希（柄号不规范化，只会更细）。其余几项未动

- **Rust 位置**：`sts2-search/src/packer.rs` `hash_canonical_key`
- **Rust 值**（读码时顺带看到，没有展开核对）：前几回合 actor_events 只进总长不进种类，而有效果按种类统计整场；牌的 `clone_of_handle` 不进，原牌与它的克隆规范键相同，而有的钩子与「找原牌」逻辑会区分；能力的 `applier_handle` 不进，而有内容读它；`pending` 只进是否存在；玩家随机数流里的 Rewards 流不进
- **原版值**：不是原版行为问题
- **影响判断**：不确定。置换表是真合并（后到的同键局面被拒收），后果比克隆上限那一条重；各项在实际搜索里能否出现「只差这个字段」的局面对没有核对
- **来源**：同上，2026-12-01

### 推演快路径的实际费用仍先截本地再加全局 rollout.rs（搜索）

- **Rust 位置**：`sts2-search/src/rollout.rs` 约 1840 行（`FastEnergyHook::BorrowedTime` 的 `(local_e + delta).max(0)`）与约 2306、2347 行（先取截到 0 的本地费用、再调全局修正钩子）
- **Rust 值**：本地修正压到 0 以下且有加费全局修正时，推演认为牌更贵（如 1），内核规则（23a2d37 起）是 0
- **原版值**：不是原版行为问题；规则真值见已修复「实际费用先把本地修正截到 0」
- **影响判断**：大概率无影响：推演只会少打这张牌（高估费用，不会打出非法动作），不影响结算正确性；调试构建里的一致性断言用的是同一截断值，不会报错。按分工不改推演
- **来源**：第六轮修实际费用时列调用方，2026-12-01

### 钩子与牌效果里的抽牌洗牌选择不当场等待（机制，近似）

- **Rust 位置**：`sts2-kernel/src/commands/card_pile.rs` 洗牌（`after_shuffle` 留下待选项后 `draw` 停下）；牌效果（`run_card_play_loop` 在 `card_on_play` 返回后才看 `state.pending`）；回合结束各步（`continue_end_player_turn` 里 BeforeSideTurnEnd、回合结束牌效果、Flush、AfterSideTurnEnd 之间不看 `state.pending`）
- **Rust 值**：牌效果里抽牌触发洗牌、StratagemPower 要选牌时，同一牌效果在抽牌之后的部分先做完，再问选择；回合结束各步里若出现这种选择，没有续行点
- **原版值**：抽牌里的洗牌选择当场等待，后面的效果在选完之后才执行
- **影响判断**：大概率无影响：只在「抽牌堆空 + StratagemPower 之类的洗牌选择 + 同一效果抽牌后还有依赖手牌的步骤」时次序不同。第六轮用临时插桩的二进制（未提交）在社区 64 根、恢复 61 根生产配置求解里统计「动作边界上仍留着待选项」：0 次（只说明这些局面里没出现丢选择，不证明不会）。AfterCardPlayed 这一处已修（915c669）
- **来源**：第六轮第 3 条顺带核对，2026-12-01
- **第七轮评估**：没改。要让牌效果在抽牌之后当场停下，需要给每个「抽牌后还有步骤」的牌效果与回合结束各步加续行点，属大改；按分工留着

### 生成牌的通用入口不检查「战斗是否在进行中」 card_pile.rs add_generated_card_to_combat（机制）

- **Rust 位置**：`sts2-kernel/src/commands/card_pile.rs` `add_generated_card_to_combat`（`add_existing_generated_card_to_combat` 有这一检查）
- **Rust 值**：战斗已不在进行中时仍建牌、记生成、发生成钩子（正在结束时不放进牌堆）
- **原版值**：`CardPileCmd.AddGeneratedCardsToCombat` 在 `!IsInProgress` 时什么也不做（读码）
- **影响判断**：大概率无影响：第六轮之后「进行中」只在动作边界变假，牌效果里调用时一直为真；只有战斗结束之后的钩子里生成牌才会不同。第七轮修 Jackpot 时在调用处补了这一检查，没有改通用入口（返回牌柄的调用方很多）
- **来源**：第七轮修 Jackpot 时读码，2026-12-01

### 记忆缓存的命中不是结果中性的：规范化键不含牌柄号，推演按牌柄号决胜（搜索）

- **Rust 位置**：`sts2-search/src/rollout.rs` `ChoiceProbeCache` / `TurnRolloutCache` 按 `hash_canonical_key` 查；`pick_rollout_choice` 用 `choice_min_key_lowest/highest`（低 32 位是牌柄号）决胜；回合 1 钩子在 `finish_choice_probe_eval` 里拼接步数修正
- **Rust 值**：同键的两个局面（只差哪张同名牌在手里 / 抽牌堆等）推演结果可以不同，命中拿到的是先写入的那一个局面的值；回合 1 钩子的拼接与整条重算在浮点上不一定逐位相等。并行确定性修复之后「谁先写」是确定的（与线程调度无关），但缓存命中仍会改变搜索走向：改动波次组成、任务次序、缓存容量都会连带改变结果
- **原版值**：不是原版行为问题
- **影响判断**：大概率无影响。社区 `q001-q09`（生产配置）插桩：整次探针命中 26 645 次里 28 次与重算不同，回合 1 钩子命中 15 485 次里 76 次不同；以前关掉两处缓存时节点数差 0.01%–0.02%，动作未变
- **来源**：并行确定性修复，2026-12-01；见 `docs/search/dop-determinism.md` 第 1 节

### 盗贼死亡时原版加回牌组的牌内核不加回 SwipePower.BeforeDeath（能力）

- **Rust 位置**：`sts2-content/src/powers/batch_n_z.rs` `PowerId::SwipePower`（`BeforeDeath`）
- **Rust 值**：不改牌组；只把偷走的牌组牌柄号记进 `semantic_history.thief_returned_deck_cards`（纯记账，终局摘要的 `deck.returnedByThiefDeath`）
- **原版值**：`SwipePower.BeforeDeath`（持有者死亡时）经 `RunState.AddCard` 立即把牌加回牌组，另加一份展示用的特殊卡牌奖励
- **影响判断**：大概率无影响（战斗结果）。牌组版本在战斗内不再被用到；只是内核终局牌组比真游戏少这张，外壳校验时用 `deck.end + returnedByThiefDeath`。`AddCard` 会不会触发 LuckyFysh 这类「牌进牌组」的遗物没有核实，若触发，内核这场的金币会少（不确定）。21 条路线核对里盗贼都逃走了，没有实测
- **来源**：终局摘要，2026-12-01（`docs/reference/terminal-summary.md` 第 3、9 节）

### 持有 HeistPower 的敌人死亡时偷回金币的额外奖励不发 HeistPower.BeforeDeath（能力）

- **Rust 位置**：`sts2-content/src/powers/batch_a_m.rs` `PowerId::HeistPower`
- **Rust 值**：不发奖励；把层数累加到 `semantic_history.gold_recoverable_on_victory`（纯记账，终局摘要的 `gold.recoverableOnVictory`）
- **原版值**：`HeistPower.BeforeDeath`（持有者 = 死者）给房间加 `GoldReward(层数, wasGoldStolenBack: true)`，胜利后在奖励界面领取
- **影响判断**：大概率无影响（战斗结果）。属于战后段，按约定由真游戏回放结算；金币定价下求解器看不到这份追回（`docs/reference/resource-pricing.md` 第 6 节），要计价得把记账字段接进评估（另派）
- **来源**：终局摘要，2026-12-01

### 回合开始的手牌选择里看不到同一回合 AfterSideTurnStart 给的牌（机制）

- **Rust 位置**：`sts2-kernel/src/engine.rs` `run_after_player_turn_start`：`AfterPlayerTurnStart` 要选择时，先建好选择请求，再跑 `AfterSideTurnStart` 与球的回合开始效果
- **Rust 值**：选项是跑 `AfterSideTurnStart` 之前的手牌（例如 Crossbow 给的牌不在选项里）
- **原版值**：正式游戏（界面选择）里 `CardSelectCmd.FromHand` 先 `SignalPlayerChoiceBegun`，等任务指派（发生在 `AfterSideTurnStart` 与球的回合开始之后）才取手牌列表，所以那些牌也在选项里
- **影响判断**：不确定：只在回合开始选手牌（EntropyPower 等）且同回合 `AfterSideTurnStart` 往手里加牌时出现；整局冒烟 `SMOKE-REGENT-07` 那场选的不是新加的牌，没碰上。离线宿主压了选牌器、不走暂停，次序本来就与正式游戏不同（第八轮第 4 节），没法用现有对拍验证
- **来源**：第八轮定位 ENTROPY_POWER 分歧时读码，2026-12-01

### 玩家死亡确认时先停用钩子、后连带杀 Osty creature.rs resolve_confirmed_death（机制）

- **Rust 位置**：`sts2-kernel/src/commands/creature.rs` `resolve_confirmed_death_with_force` → `cleanup_confirmed_death_creature`（停用玩家钩子）之后才杀 Osty
- **Rust 值**：Osty 死亡时玩家钩子已停用，且已算「战斗正在结束」
- **原版值**：`KillWithoutCheckingWinCondition` 先杀 Osty，再 `DeactivateHooks`、`HandlePlayerDeath`，回到 `Kill` 才 `LoseCombat`
- **影响判断**：大概率无影响：只在败局已确认之后，影响 Osty 死亡监听者里的命令
- **来源**：第八轮批次 C 读码，2026-12-01

### 钢笔尖 PenNib 不经出牌的牌伤害在计数 9 时不加倍（遗物）

- **Rust 位置**：`sts2-content/src/relics/mod.rs` PenNib `ModifyDamageMultiplicative`（要求有出牌上下文且是记下的那次出牌）
- **Rust 值**：只给记下的那次出牌加倍
- **原版值**：`AttackToDouble` 为空时，来源牌不在打出区且 `AttacksPlayed == 9` 也给 2 倍
- **影响判断**：大概率无影响：没找到实战走得到的来源（带来源牌、不经出牌、又是强化攻击的伤害），主要是预览
- **来源**：第八轮修 PenNib 计数时读码，2026-12-01

---

### HotKernel 回放校验在击杀 / 蜈蚣同时死时误拒 Rust 路线（上游裁判，不修）

- **Rust 位置**：不是 Rust 的问题；上游 `upstream/CombatSolver/src/HotKernel/`：`Sim/HotCombatEngine.Damage.cs` `GainStars`（约 1327–1343 行）与 `GainEnergy`（约 1311–1318 行）不查正在结束，`Sim/Content/HotRelics.cs` GremlinHorn（约 1879–1881 行）击杀后照样加能量、抽牌；蜈蚣三段在同一动作里全死时只记 1 段死亡、战斗不结束（推断与 `Sim/Content/HotMonsters.cs` `HasPendingDeathContinuationPower` / `AreAllOtherReattachSegmentsDead` 逐段判断有关）
- **Rust 值**：与真游戏一致（真游戏回放核实）
- **原版值**：`PlayerCmd.GainStars` / `GainEnergy` 正在结束时不加；`CardPileCmd.Draw` 正在结束时不抽；蜈蚣三段都死时战斗结束
- **影响判断**：大概率无影响于 Rust 结果，但 `--versus` 与游戏内 Materializer 会因此拒绝正确的 Rust 路线（`Stars mismatch`、`Energy mismatch`、`HandCount mismatch`、`killed enemy count mismatch`）。整局系统用真游戏回放，不受影响
- **来源**：求解器对比拒绝的定位（`docs/fidelity/versus-rejects.md` 2.3、2.4 节），2026-12-01


## 抓取器与内核的接口约定问题

两边各自对原版自洽，混用时出错。不是内核相对原版的错误，单独列出。（第六轮后本节暂无条目：停在待选项上的状态已可导出，移到已修复。）

### 终局摘要的「开战」基线是导入那一刻

- **现状**：`terminalSummary` 的 `delta` / `changes` / 随机数流 `consumed` 都相对 `import_live_state` 记下的基线（`RootStaticContext.terminal_baseline`）。从开战第 1 回合导入时就是开战状态；从战斗中途导入时只含导入之后的部分。成长计数只有在导入的状态带了 `growthRewards`（Rust 自己导出时才带）时才是整场的
- **外壳侧处理**：整场口径自己拿开战时的值相减；校验回放时在 `Hook.AfterCombatEnd` 入口取真游戏的值（之后原版战后段会回血、改计数并消耗随机数流）
- **来源**：终局摘要，2026-12-01（`docs/reference/terminal-summary.md` 第 1、9 节）

### 恢复语料里没有宿主请求的根缺地图坐标，回放时新生成怪物的随机数与真游戏不同

- **现状**：`corpus/restored/roots/` 里 `q008-o034`、`q010-o042` 没有宿主请求，根状态缺 `mapCol` / `mapRow`（导入为 0）；内核按地图坐标给战斗中新生成的怪物定随机数种子（`sts2-kernel/src/commands/creature.rs`），所以 `q008-o034` 打死地精佣兵后，肥地精与鬼祟地精的 `monster.rng` 与真游戏不同（6 步实质差异，结局不受影响）
- **处理**：回放工具的输入问题，不是内核错；有宿主请求（带坐标）的根不会这样。用这两根做回放时把坐标补进根状态
- **来源**：终局摘要的 21 条路线核对，2026-12-01

### 内核没有 DEPRECATED_RELIC（`RELIC.DEPRECATED_RELIC`）

- **现状**：原版 `SaveUtil` 把存档里认不出的遗物（社区原局里玩家带的内容模组遗物）换成 `DeprecatedRelic`，这个类只覆写了稀有度与可堆叠，没有任何钩子，战斗里也没有按遗物个数结算的效果；内核没有这个 ID，导入报 `unsupported Relic`（`q001-q02`）
- **宿主侧处理**：恢复导出时去掉它（`tools/lockstep-host/CaptureSupplement.cs` `StripDeprecatedRelics`，`RestoreRunner` 导出根与宿主请求时调用），其余遗物相对次序不变；与原版对这局的处理等价，不等价于玩家装着那个模组时的真实对局
- **内核该怎么表示**：加一个没有任何钩子的 `RelicId::DeprecatedRelic`（可堆叠），导入后什么也不做
- **来源**：抓取缺口补充，2026-12-01（`docs/fidelity/capture-gaps-and-private-fields.md`）

---

## 已修复

分叉（标签 `upstream-pristine`）之后修复的条目，原文保留，末尾补「修复」一行。前 9 条在 `fork/known-issues` 分支（第一轮，`docs/fidelity/fork-fixes-round1.md`），之后的在 `fork/round2` 分支（第二轮，`docs/fidelity/fork-fixes-round2.md`），其后 7 条在 `fork/round3` 分支（第三轮，`docs/fidelity/fork-fixes-round3.md`），其后 17 条在 `fix/kernel-round4` 分支（第四轮，`docs/fidelity/fork-fixes-round4.md`，含 4 条转译审计条目与 4 条对拍未归因项），其后 10 条在 `fix/kernel-round5` 分支（第五轮，`docs/fidelity/fork-fixes-round5.md`，含未分层私有字段分诊确认的 5 条），其后 6 条在 `fix/kernel-round6` 分支（第六轮，`docs/fidelity/fork-fixes-round6.md`），最前面 6 条在 `fix/kernel-round7` 分支（第七轮，`docs/fidelity/fork-fixes-round7.md`，其中 Decimillipede 一条核实为与原版一致、未改代码）。其后 3 条在 `fix/versus-rejects` 分支（求解器对比拒绝的定位，`docs/fidelity/versus-rejects.md`）。其后 5 条在 `fix/kernel-round8` 分支（第八轮，`docs/fidelity/fork-fixes-round8.md`：整局冒烟的对不上与「战斗正在结束」审计批次 A / B / C）。最前面的条目在 `tools/laplace-host-fixes` 分支（整局外壳的修正）。

### 正式外壳没有带上「事件战在某一步里结束，这一步算已执行」的修正（外壳）

- **位置**：`tools/laplace-host/ShellCombat.cs`（摸底工具里的同一修正在 `tools/laplace-host-spike/SmokeFight.cs`，见 `fidelity/fork-fixes-round8.md` 甲 5）
- **现象**：BATTLEWORN_DUMMY 事件战里，打死假人的那一步在真游戏里执行并结束了战斗，外壳把它当成没执行，报「真游戏已结束而内核未结束」
- **影响判断**：不改变对局结果（战后段由原版走完），但这类场次的终局比较会报对不上，拉低一致率
- **来源**：同一次验收小样，121 场里 2 场，都是 BATTLEWORN_DUMMY
- **修复**：`tools/laplace-host-fixes` 分支。外壳回放里真游戏在执行某一步时结束了战斗（动作之后抛异常、战斗已不在进行），这一步计入已执行、内核用这一步的响应比结局（段记录 `goneDuringStep`）；另外训练假人超时逃走（`BattlewornDummyEventEncounter.RanOutOfTime`）时真游戏一侧按负算（父事件走失败收尾，内核记 EventDefeat）。重跑 `DEFECT:ACC3`、`NECROBINDER:ACC5`（标准模式、进阶 10）：各自第 21 场 BATTLEWORN_DUMMY（V3 超时逃走、V1 打死假人）终局比较通过，两局 0 场对不上

分叉（标签 `upstream-pristine`）之后修复的条目，原文保留，末尾补「修复」一行。前 9 条在 `fork/known-issues` 分支（第一轮，`docs/fidelity/fork-fixes-round1.md`），之后的在 `fork/round2` 分支（第二轮，`docs/fidelity/fork-fixes-round2.md`），其后 7 条在 `fork/round3` 分支（第三轮，`docs/fidelity/fork-fixes-round3.md`），其后 17 条在 `fix/kernel-round4` 分支（第四轮，`docs/fidelity/fork-fixes-round4.md`，含 4 条转译审计条目与 4 条对拍未归因项），其后 10 条在 `fix/kernel-round5` 分支（第五轮，`docs/fidelity/fork-fixes-round5.md`，含未分层私有字段分诊确认的 5 条），其后 6 条在 `fix/kernel-round6` 分支（第六轮，`docs/fidelity/fork-fixes-round6.md`），最前面 6 条在 `fix/kernel-round7` 分支（第七轮，`docs/fidelity/fork-fixes-round7.md`，其中 Decimillipede 一条核实为与原版一致、未改代码）。其后 3 条在 `fix/versus-rejects` 分支（求解器对比拒绝的定位，`docs/fidelity/versus-rejects.md`）。最前面 5 条在 `fix/kernel-round8` 分支（第八轮，`docs/fidelity/fork-fixes-round8.md`：整局冒烟的对不上与「战斗正在结束」审计批次 A / B / C）。最前面 1 条在 `fix/search-hp-lost` 分支（搜索统计口径）。

### 求解器自称的掉血与按路线重走的掉血不一致（搜索统计口径）

- **Rust 位置**：`sts2-ffi/src/resident.rs` 取回终局状态时的核对（`hpLost mismatch`）；差异的来源在搜索侧的掉血统计，未定位
- **Rust 值**：同一条路线，搜索报告的累计掉血比内核逐步执行得到的多。实测一例：开战生命 34、终局生命 17，逐步执行累计掉血 17，搜索自称 19
- **原版值**：不是原版行为问题（逐步执行的结果与真游戏一致的那一侧是内核）
- **影响判断**：会影响使用——常驻句柄带 `returnFinalState` 时把它当作 `InternalError`（`route_replay_mismatch`）返回，整局外壳据此中止这一局；命令行批跑走的是另一条路径（终局生命取重走的结果），所以以前没有暴露。搜索按偏多的掉血给路线打分，可能略微偏保守
- **来源**：正式外壳合入后的验收小样（2026-12-01，6 局 121 场里出现 1 次）。复现：`cd python && python3 -m laplace.host_client.runner --out <目录> --runs REGENT:ACC4`，第 22 场（第 3 幕 KNIGHTS_ELITE）；该场的根状态在运行产物的 `logs/repro/REGENT-ACC4-Standard-A10_c021-seg0-solve-error/root.json`，用 `sts2 bench <根> --policy tools/policy-lab/policies/prod.json --dop 1` 可见「掉血 19、终局生命 17」
- **修复**：`fix/search-hp-lost` 分支 e6b61a7、0115306。**只是统计口径，不是状态分歧**：搜索节点上的 `cumulative_hp_lost` 就是内核状态里的整场累计值（打包 / 解包原样带着），终局节点的值与逐步重走的终局累计相同（这一例都是 19，终局生命都是 17）；差别在于根状态本场已掉过 2 点（第 3 幕开战时就带着 `cumulativeHpLost` = 2），而 `SearchStatistics.hp_lost` 直接取了终局节点的整场累计（`sts2-search/src/coordinator.rs` 组装响应处 `hp_lost: selected.hp_lost`；进度回调的 `best_hp_lost` 同样），常驻句柄的核对按「终局累计减根累计」算。命令行各处（`refine.rs`、`audit.rs`、`teacher.rs`、`solve_host.rs`）以前知道这个口径、各自减根累计补偿；`bench` 核对用的是补偿后的值（所以 `matchesSearch` 为真），打印与写出 `hpLost` 时又加回根累计（所以显示 19）。搜索内部的评分、剪枝、排序用的是相对根的量，或对同一根的所有节点同加一个常数，不受影响，上面「搜索按偏多的掉血打分」不成立。改法：`SearchStatistics.hp_lost` 与 `SearchProgress.best_hp_lost` 统一为从根起掉的血（终局累计减根累计），去掉命令行各处的补偿（中途重解时加上前缀掉的血）；`bench` 另把最终报告的掉血与回放再核对一次，不一致时 `matchesSearch` 为假、「掉血」列标 `!`；常驻句柄的核对不变。同一根因的另一处：束宽组合基线的「已证明零战损」判定 `out.hp_lost == 0` 也用整场累计，根已掉过血时永远不成立，改为与根累计比较（0115306，只影响根已掉过血、零战损且闭包证明不回血的根）。频率（生产配置、并行度 1）：整局冒烟根随机抽 300 根里 7 根自称 ≠ 重走；连同全部 25 根「根累计非零」的根共 317 根，修复前 23 根不一致（打赢的 23 根全部），差值都恰好等于根累计（4 点 20 根、3 点 1 根、2 点 2 根），只有这一种原因，修复后清零（317 根节点数、动作序列、v2 逐根不变，只有这 25 根的 `hpLost` 变小一个根累计值；「已证明零战损」一改在这批根里没有触发）。社区 64 根（根累计都是 0）修复前后节点数、动作序列、v2、`hpLost` 逐根相同。测试 `sts2-ffi/tests/resident.rs` 的 `hp_lost_counts_from_root_when_root_already_lost_hp`、`sts2-cli/tests/bench_hp_lost.rs`（根在 `sts2-ffi/tests/data/hp-lost-regent-knights-elite.json`）。注意：根累计非零的根，新 `bench` 结果的 `hpLost` 比旧结果文件小一个根累计值，拿旧结果做 `sts2 compare` 时会显示为掉血变化

### 玩家生命归零就算「战斗正在结束」 hooks.rs is_ending_checked（机制）

- **Rust 位置**：`sts2-kernel/src/hooks.rs` `is_ending_checked` 与缓存路径 `is_ending_checked_cache_ready`
- **Rust 值**：玩家生命 ≤ 0 立即算正在结束：致死那一下的 AfterCurrentHpChanged / AfterDamageGiven / AfterBlockBroken、BeforeDeath、复活类遗物的 AfterPreventingDeath 里的命令（施加能力、格挡、能量等）都被跳过
- **原版值**：要等 `CreatureCmd.Kill` 处理完、所有玩家都死时 `LoseCombat` 置 `PendingLoss` 才算；窗口里命令照常执行
- **影响判断**：会改变战斗结果（只在死亡被阻止时）：RedSkull 在致死那一下记了「给过力量」但力量被跳过，LizardTail 救回后少 3 力量
- **来源**：`docs/fidelity/combat-ending-audit.md` 第 4 节 #8
- **修复**：0b0fb59（第八轮批次 C），玩家死亡确认（钩子已停用或在推迟清理列表里）之后才算；测试 `relics_a_m::lethal_hit_window_is_not_ending_before_kill_so_red_skull_strength_survives_lizard_tail`、`player_death_counts_as_ending_only_after_kill_resolves`

### 弃牌与 MakeItSo 回手在战斗正在结束时照常移牌 card.rs discard_and_draw、regent.rs MakeItSo（机制）

- **Rust 位置**：`sts2-kernel/src/commands/card.rs` `discard_and_draw`；`sts2-content/src/cards/regent.rs` MakeItSo 的 `AfterCardPlayedLate`；`sts2-content/src/lib.rs` 位图快路径里 MakeItSo / RightHandHand 两个分支
- **Rust 值**：不查正在结束：照常弃牌、记弃牌、抽牌；MakeItSo / RightHandHand 用 `add_sync` 回手
- **原版值**：`CardCmd.DiscardAndDraw` 开头 `IsOverOrEnding` 返回；`CardPileCmd.Add` 在 `IsEnding` 时不移动
- **影响判断**：大概率无影响（只改终局牌堆与战斗内计数）
- **来源**：`docs/fidelity/combat-ending-audit.md` 第 4 节 #1–#4
- **修复**：1ffe476（批次 A，私有副本改调内核版）、994a48b（批次 B，快路径分支删掉）；测试 `cards_silent::discard_and_draw_does_nothing_while_combat_is_ending`、`cards_regent_necro::make_it_so_stays_put_when_third_skill_ends_combat`、`make_it_so_and_right_hand_hand_fast_path_respect_combat_ending`

### 着迷（官方中文名未核对） Enthralled 拦下从消耗堆等处自动打出的牌（牌）

- **Rust 位置**：`sts2-content/src/cards/colorless_special.rs` Enthralled 的 `ShouldPlay`；`sts2-kernel/src/hooks.rs` `should_play`
- **Rust 值**：用「被打出的牌在不在打出区」猜是否自动打出；从消耗堆 / 抽牌堆 / 弃牌堆 / 手牌自动打出的牌不在打出区，被拦下（移回结算牌堆、不掷随机目标）
- **原版值**：`Enthralled.ShouldPlay` 只在 `AutoPlayType.None`（手动出牌）时拦；`CardCmd.AutoPlay` 传 `Default`，放行
- **影响判断**：会改变战斗结果：整局冒烟 `SMOKE-REGENT-06` 第 43 层第 3 回合 Bombardment 没自动打出，内核没打赢而真游戏赢了
- **来源**：整局冒烟 `docs/host/run-smoke.md` 第 3.3 节第 3 类
- **修复**：7fa927f，`HookArgs::AutoPlayCard` 区分自动打出；测试 `cards_regent_necro::regent_bombardment_autoplays_from_exhaust_with_enthralled_in_hand`；重跑后这场一致

### 钢笔尖 PenNib 计数导出没取模（遗物）

- **Rust 位置**：`sts2-content/src/relics/mod.rs`、`relics/batch_n_z.rs`、`lib.rs` 的 PenNib BeforeCardPlayed
- **Rust 值**：`PenNib._attacksPlayed` 只加不取模（10、20…），判定 `% 10 == 0`
- **原版值**：`PenNib.AttacksPlayed` 的 setter 存 `value % 10`
- **影响判断**：大概率无影响（加倍时机对），但终局摘要 / 导出值不同，搜索去重也受影响
- **来源**：整局冒烟第 3.3 节第 2 类（11 场）
- **修复**：01293a7；测试 `terminal_summary::pen_nib_counter_is_stored_mod_10_like_vanilla`；重跑后 0 场

### 终局摘要比较把小偷还回的牌并进终局牌组（工具口径）

- **Rust 位置**：不是内核规则；`tools/lockstep-host/RouteReplay.cs` `CompareTerminalSummary` 的 `deck` 比较、`docs/reference/terminal-summary.md` 第 3 / 9 节
- **Rust 值**：比较用 `deck.end + returnedByThiefDeath`
- **原版值**：`SwipePower.BeforeDeath` 的 `RunState.AddCard` 不放进牌组，牌靠 `SpecialCardReward` 在奖励界面领取时才进牌组
- **影响判断**：无（战斗过程一致），整局冒烟 19 场误报
- **来源**：整局冒烟第 3.3 节第 1 类
- **修复**：25eb1f8，`deck` 只比 `deck.end`，还回的牌另比房间 `SpecialCardReward`（`thiefReturnedCards`）；重跑后一致

### 常驻句柄的策略覆盖表只认 `allowRandomCards`，不认新名 `allowRngPotions`

- **现状**：`SearchPolicy` 的新名 `allowRngPotions` 在直接反序列化的入口与 `sts2` 的策略文件里与旧名等价；常驻句柄（`sts2-ffi/src/resident.rs`）按序列化后的键校验覆盖表，序列化仍写旧名，所以写新名会报 `unknown policy key`
- **处理**：在 `resident.rs` 合并覆盖表前加别名映射（照 `sts2-cli/src/policy.rs` 的 `normalize_aliases`），本任务没改 `resident.rs`
- **来源**：终局摘要与进战完整性，2026-12-01
- **修复**：`resident.rs` 合并覆盖表前把顶层别名换成序列化名（两个同时写报 `invalid_policy`），测试 `unknown_state_keys_strict_mode_and_policy_alias`；分支 `search/pricing-gaps`（`docs/reference/ffi-resident-handle.md` 第 4 节）

### 击杀最后一个敌人的牌送回弃牌堆、RightHandHand 回手 engine.rs conclude_card_play（机制）

- **Rust 位置**：`sts2-kernel/src/engine.rs` `conclude_card_play` 用 `card_pile::add_sync` 把打出的牌送回结算牌堆；`sts2-content/src/cards/necrobinder.rs` RightHandHand 的 `AfterCardPlayedLate` 用 `add_sync` 回手
- **Rust 值**：都不查「战斗正在结束」：击杀最后一个敌人的牌进弃牌堆；弃牌堆里的 RightHandHand 回手
- **原版值**：`OnPlayWrapper` 收尾与 RightHandHand 都走 `CardPileCmd.Add`，`CombatManager.IsEnding` 时不移动：牌留在打出区，RightHandHand 留在弃牌堆（`Hook.AfterCardPlayed` 不受 `ShouldSkipCombatEffect` 门控，钩子照样触发，只是移动失败）
- **影响判断**：大概率无影响（只改终局牌堆），但会让 HotKernel 回放校验拒绝 Rust 路线（`HandCount mismatch`）
- **来源**：求解器对比 `s9101` 第 4 场被拒，真游戏回放核实（终局手牌 4、`BASH+1` 在打出区）
- **修复**：83e17e3；测试 `cards_regent_necro::killing_blow_leaves_card_in_play_and_right_hand_hand_in_discard`；重跑后被采纳

### 地精号角（官方中文名未核对） GremlinHorn 在战斗正在结束时加能量（遗物）

- **Rust 位置**：`sts2-content/src/relics/batch_a_m.rs` `RelicId::GremlinHorn`（私有 `gain_energy_direct`）
- **Rust 值**：直接加能量，不查正在结束，也不过能量增益修正
- **原版值**：`PlayerCmd.GainEnergy`：`IsEnding` 时不加；否则过 `Hook.ModifyEnergyGain`
- **影响判断**：会改变战斗结果（有能量增益修正时战斗中途也不同，如 NoEnergyGain 类效果）；击杀最后一个敌人时只改终局能量
- **来源**：求解器对比 `s9102` 第 5 场、`BIG-REGENT-ELITE-00`，真游戏终局能量 0、Rust 1
- **修复**：83e17e3，改用 `gold::gain_energy`；测试 `relics_a_m::gremlin_horn_no_energy_when_last_enemy_dies`

### 自动打出的牌在固定目标死后随机改打别人 autoplay.rs play_cards_core（机制）

- **Rust 位置**：`sts2-kernel/src/commands/autoplay.rs` `play_cards_core`
- **Rust 值**：`AnyEnemy` / `AnyAlly` 的固定目标不在活着的候选里时用 `CombatTargets` 随机重抽
- **原版值**：`CardCmd.AutoPlay` 只在目标为空时随机选；非空照用，不查死活（KnifeTrap 的目标被打死后，剩下的小刀仍打它、不造成伤害）
- **影响判断**：会改变战斗结果：`BIG-SILENT-BOSS-07` Rust 路线因此自称胜 57，真游戏战败
- **来源**：求解器对比 `BIG-SILENT-BOSS-07` 被拒，真游戏回放第 12 步 `KNIFE_TRAP` 起分歧
- **修复**：8d38239；测试 `cards_silent::knife_trap_keeps_dead_target_for_remaining_shivs`；重跑后被采纳，新路线真游戏胜 50 与自称一致

### 纸蛙（官方中文名未核对） PaperPhrog 对宠物（Osty）的攻击也加易伤倍率 hooks.rs modify_vulnerable_multiplier（遗物）

- **Rust 位置**：`sts2-kernel/src/hooks.rs` `modify_vulnerable_multiplier`：伤害来源是玩家**或宠物**（`c.is_player || c.is_pet()`）时都把玩家遗物列为监听者；`sts2-content/src/relics/batch_n_z.rs` 与 `relics/mod.rs` 的 `RelicId::PaperPhrog` 臂只看目标不是玩家、是有力攻击
- **Rust 值**：Osty 的攻击打易伤敌人时倍率 1.5 + 0.25 = 1.75
- **原版值**：`VulnerablePower.ModifyDamageMultiplicative` 只取 `dealer.Player?.GetRelic<PaperPhrog>()`；Osty 是怪物生物、`Player` 为空，纸蛙不生效，倍率 1.5（同一处的 `CrueltyPower` 显式查了 `PetOwner`，纸蛙没有）（读码）
- **影响判断**：会改变战斗结果：带纸蛙的亡灵契约师用 Osty 的攻击（Unleash 等）打易伤敌人时，Rust 伤害偏高
- **来源**：抓取缺口与私有字段核实（`docs/fidelity/capture-gaps-and-private-fields.md`），记账层 `damageHistory[*].intendedHpLoss` Rust 22、真游戏 19（实测：6 + Osty 生命 7 = 13，×1.75 → 22、×1.5 → 19；目标有 HardToKill 把两边实际失血都压到 9，所以实质层没报）。复现包 `target/lockstep/cg-f128/repro/book/damageHistory___.intendedHpLoss/f128-s010/`（`--fights 150 --seed 7003 --phase all --fight-start 128 --fight-count 1 --anchor fight`）
- **修复**：2842a06，`hooks::modify_vulnerable_multiplier` 只在攻击者是玩家本人时把遗物列为监听者，宠物仍经主人身上的能力拿到 CrueltyPower；测试 `cards_regent_necro::paper_phrog_ignores_osty_attacks_on_vulnerable_enemy`；复现包 `cg-f128 f128-s010` 重放后 22 → 19，与真游戏 0 处差异。同类排查：原版认宠物主人的遗物 / 能力共 13 个，Rust 认宠物的 10 处逐个对上，只有这一处多认（第七轮，`docs/fidelity/fork-fixes-round7.md`）

### 卡牌格挡记录漏掉「无力 + 招式」的格挡 state.rs record_block_gain_tk（机制）

- **Rust 位置**：`sts2-kernel/src/state.rs` `record_block_gain_tk` / `record_block_gain`：只在 `props.is_powered_block()`（有 Move 且没有 Unpowered）时往 `semantic_history.card_block_gains` 记一条
- **Rust 值**：`Unpowered | Move` 的卡牌格挡（如 Entrench 把格挡翻倍那一下）不记
- **原版值**：唯一的读者 `UnmovablePower.ModifyBlockMultiplicative` 数本回合 `BlockGainedEntry` 里 `Props.IsCardOrMonsterMove()`（只看 Move）的、按出牌去重；`Unpowered | Move` 的也算（读码）。抓取器同口径导出
- **影响判断**：会改变战斗结果：带 UnmovablePower 时，本回合先打出 Entrench 一类再打格挡牌，原版第二张不再翻倍，Rust 仍翻倍（Rust 的 Unmovable 臂读 `card_block_gains`，`batch_n_z.rs`）。对拍里只实测到记录少一条，那几场没有 Unmovable，没有构造翻倍的实例
- **来源**：抓取缺口与私有字段核实，记账层 `semanticHistory.cardBlockGains` Rust 少一条（`cg1-hr-4026-a` 第 89 场第 12 步打出 Entrench 起；`cg1-sweep-4026-a` 另两场）
- **修复**：83465c5，三个记录入口改为只看 Move 标志；测试 `powers_n_z::unmovable_counts_unpowered_move_block_from_entrench`；复现包 `cg9-hr-4026-a f89-s012` 重放后 `cardBlockGains` 与真游戏一致（第七轮，`docs/fidelity/fork-fixes-round7.md`）

### 从牌堆里自动打出的牌按「已在打出区」算费用 autoplay.rs play_cards_core（机制）

- **Rust 位置**：`sts2-kernel/src/commands/autoplay.rs` `play_cards_core`（`move_to_play` 时先 `add_sync(.., PileType::Play)`），之后 `engine.rs` `play_internal_with_prepaid` 才 `resolve_energy_cost` 得到本次出牌的 `energy_value`
- **Rust 值**：从抽牌堆等处自动打出的牌在打出区里算费用；看所在牌堆的费用修正（VoidFormPower 只对手牌 / 打出区的牌免费）因此生效，`energy_value` 为 0
- **原版值**：`CardCmd.AutoPlay` 只在牌不在任何牌堆时才先放进打出区；从抽牌堆自动打出时 `ResourceInfo.EnergyValue = EnergyCost.GetAmountToSpend()` 在牌还在抽牌堆时算，VoidForm 不生效，是原费用（读码）
- **影响判断**：会改变战斗结果（小）：`zeroCostAttacksStartedThisTurn`（FeralPower 读）多计，其余读本次 `EnergyValue` 的效果同理；只在「看牌堆的费用修正 + 从非手牌处自动打出」时出现
- **来源**：第五轮遗留的 F26，本轮实测复现：`cg1-all-7003` 第 53 场第 6 步，VoidForm 2 层、本回合第 2 张牌 Uproar 自动打出抽牌堆的 Strike，Rust 计数 3、真游戏 2；复现包 `target/lockstep/cg1-all-7003/repro/other/player.counters.zeroCostAttacksStartedThisTurn/f53-s006/`
- **修复**：02b81a7，`play_cards_core` 只把不在任何牌堆的牌先放进打出区，其余留在原牌堆里算费用；不打出直接进结果堆的两个分支照原版先进打出区；测试 `powers_n_z::autoplay_from_draw_pile_prices_card_in_draw_pile_not_play`；复现包 `cg1-all-7003 f53-s006` 重放后计数 3 → 2，与真游戏 0 处差异（第七轮，`docs/fidelity/fork-fixes-round7.md`）

### 牌导致的减最大生命连带的失血缺来源与 Move 标志 colorless_special.rs lose_max_hp（卡牌）

- **Rust 位置**：`sts2-content/src/cards/colorless_special.rs` `lose_max_hp`：新最大生命低于当前生命时，按 `UNBLOCKABLE | UNPOWERED`、来源与来源牌都为空调 `damage::damage_targets`
- **Rust 值**：这一下失血的 `damageHistory` 条目 `dealerCreatureHandle`、`cardSourceHandle` 为空，`props` 不含 Move；结算中按来源 / 招式分发的钩子拿到的也是空来源、非招式
- **原版值**：`CreatureCmd.LoseMaxHp` 有来源牌时按 `Unblockable | Unpowered | Move`、来源牌为这张牌调 `Damage`（该重载把来源设为牌的主人，即玩家）（读码）
- **影响判断**：不确定：读 `damageHistory` 来源的两处都要求承伤者是敌人（同已修复的「自伤牌的伤害来源」条），历史这一层无影响；按 Move 标志或来源过滤的失血钩子没有逐个核对
- **来源**：抓取缺口与私有字段核实，`cg9-hr-4026-a` 第 69 场（Regent 打出 Brightest Flame 减 2 最大生命连带失血 2）起 25 步，记账层 `damageHistory[*].dealerCreatureHandle/cardSourceHandle/props`（实测；`damage-history-cancel-equal` 消去相同条目后只剩这一条）；复现包 `target/lockstep/cg9-hr-4026-a/repro/book/damageHistory___.dealerCreatureHandle/f69-s009/`
- **修复**：9cf96c1，`colorless_special::lose_max_hp` 加来源牌参数，有来源牌时按 `UNBLOCKABLE | UNPOWERED | MOVE`、来源为玩家；Brightest Flame 传自己，PaperCutsPower 那份照原版传空；测试 `cards_regent_necro::brightest_flame_max_hp_loss_damage_has_card_source_and_move`；复现包 `cg9-hr-4026-a f69-s009` 重放后与真游戏 0 处差异。按 Move 或来源过滤、可能被这一下触发的读者核对过：RupturePower 按来源牌把加力量推迟到出牌结束（与原版一致），其余读 Move 的是格挡类或怪物能力（第七轮，`docs/fidelity/fork-fixes-round7.md`）

### 星费全局修正不看牌是否在战斗牌堆 ordering.rs resolve_star_cost（机制）

- **Rust 位置**：`sts2-kernel/src/ordering.rs` `resolve_star_cost`、引擎可打出判断
- **Rust 值**：总是调星费修正钩子
- **原版值**：`CardModel.GetStarCostWithModifiers` 只在牌位于战斗牌堆时调 `Hook.ModifyStarCost`，否则返回当前星费（读码）
- **影响判断**：大概率无影响：查询星费的牌几乎都在战斗牌堆里（手牌、抽牌堆等），不在的（刚生成、还没入堆的牌）很少被问星费；没有构造实例
- **来源**：第六轮核对费用函数族，2026-12-01
- **修复**：26da99b，`resolve_star_cost` 在牌不在战斗牌堆时直接返回当前星费。现有两个监听者（VoidFormPower、BrilliantScarf）本来只认手牌 / 打出区，所以现有内容里不可观察，没有修复前失败的用例（第七轮，`docs/fidelity/fork-fixes-round7.md`）

### Decimillipede 被眩晕后打死的段会在死亡状态下执行跟进招式（怪物，待核实）

- **Rust 位置**：`sts2-content/src/powers/batch_n_z.rs` ReattachPower AfterDeath（29a9860 起照原版不强制切换）
- **Rust 值**：段被眩晕后同回合被打死，下回合执行眩晕招式，再转到眩晕前的招式（单元测试里是 WRITHE_MOVE），而不是 DEAD → REATTACH
- **原版值**：读码同样如此（`SetMoveImmediate` 不换、敌方回合对仍在战斗里的生物照常 `TakeTurn`）；死亡的段执行攻击招式时原版的实际表现没有在真游戏里验证
- **影响判断**：不确定，只在先眩晕、再打死某一段时出现
- **来源**：第六轮第 5 条，2026-12-01
- **结论**：与原版一致，未改代码。原版死亡的段不移出战斗（ReattachPower 阻止移除），敌方回合对仍在战斗里的生物照常 `TakeTurn`，不看是否死亡；攻击命令在攻击者已死时不出伤害，Rust 同样（读码）（第七轮，`docs/fidelity/fork-fixes-round7.md`）

### 南瓜蜡烛（官方中文名未核对） PumpkinCandle 的剩余场数没被抓取（抓取）

- **现状**：原版 `PumpkinCandle` 的剩余场数是普通私有字段 `_kindleCount`（拿到时设为 5，每场战斗结束减 1），大于 0 时 `ModifyMaxEnergy` 每回合 +1 最大能量。上游抓取器 `InCombatLiveStateCapturer.PrivateState.cs` 的 `CaptureRelic` 没有 PumpkinCandle 分支，导出的遗物私有字段为空；Rust（`sts2-content/src/relics/batch_n_z.rs` `RelicId::PumpkinCandle`）读的键是 `PumpkinCandle.<KindleCount>k__BackingField`（按自动属性的写法命名，原版没有这个字段），缺省 0
- **后果**：从真游戏抓取的状态里，拿到南瓜蜡烛后的前 5 场战斗 Rust 每回合少 1 能量。定向对拍 `rc-tgt1 f32`（`_kindleCount = 3`）每次结束回合都在 `player.energy` 发散（真游戏 4、Rust 3），12 次
- **影响判断**：会改变战斗结果（前 5 场每回合少 1 能量）
- **建议**：抓取器补 `fields["PumpkinCandle._kindleCount"] = IntVal(candle._kindleCount)`，Rust 键名同步改为 `PumpkinCandle._kindleCount`（两边一起改，单改一边仍读不到）。本任务不改抓取，Rust 键名也没动
- **同类（读码，均不影响锁步对拍）**：Rust 读、抓取器不写的遗物私有键还有 `BoneTea._combatsLeft`、`EmberTea._combatsLeft`、`TeaOfDiscourtesy._combatsLeft`、`Girya._timesLifted`、`FurCoat._actIndex`/`_markedCoordinates`（只在开战时用，锁步从开战后的状态出发）、`FishingRod`/`ToyBox`/`WongosMysteryTicket`/`SilverCrucible`/`PaelsTooth` 的计数（战斗外）、`PenNib._doubleDamageCard`/`_doubleDamagePlayOrdinal`、`Toolbox._pendingCandidates`（只在出牌或选择途中非空，步边界为空）。若别的项目用抓取的状态再由 Rust 自己开下一场战斗，开战类的几项也要补
- **来源**：遗物触发覆盖，2026-12-01；见 `docs/fidelity/relic-coverage.md`
- **修复**：`tool/capture-gaps` 分支：宿主补充抓取 `tools/lockstep-host/CaptureSupplement.cs` `AugmentRelicFields` 在每次抓取后补上 `PumpkinCandle._kindleCount`（以及同类的 `BoneTea` / `EmberTea` / `TeaOfDiscourtesy._combatsLeft`、`Girya._timesLifted`，只在缺失时补，上游抓取器未改）；
Rust 键名改为原版真实字段名 `PumpkinCandle._kindleCount`（8aa0bc1，测试 `pumpkin_candle_reads_original_kindle_count_field`）。
定向场景 `--scenario-set relic-fields`（`_kindleCount` = 3 与 1 各一场，同 `rc-tgt1 f32` 的设置）：只补抓、不改键名时仍每次结束回合在 `player.energy` 发散（8 次，真游戏 4、Rust 3），两样都改后 0 次，三层无差异（实测，`docs/fidelity/capture-gaps-and-private-fields.md` 第 E 节）。
清单里其余几项（FurCoat、FishingRod、ToyBox、WongosMysteryTicket、SilverCrucible、PaelsTooth、PenNib 的双倍伤害记录、Toolbox 的待选候选）在步边界的抓取里不起作用或为空，没有补

### 生产配置并行度 4 下批跑结果不完全可复现（搜索）

- **Rust 位置**：`sts2-search` 并行波次里的记忆缓存（`TurnRolloutCache`、`ChoiceProbeCache`，见下面「补充」；原记「束宽组合与并行展开，具体来源未定位」）
- **Rust 值**：同一二进制、同一根（`corpus/restored/roots/q001-q04-silent-lagavulin-matriarch-boss.json`，`prod-boss.json`，`--dop 4`，不限时）重复运行，展开节点数在 324936 / 324939 / 324942 之间变化，动作序列相同
- **原版值**：不是原版行为问题；`sts2 bench --help` 写的是并行度「不影响结果」
- **影响判断**：大概率无影响（这一根动作与成绩不变），但会让语料 `--exact` 回归出现与改动无关的差异；第三轮每条回归都在 restored-prod 里看到这一根
- **来源**：第三轮修复回归，2026-11-30 实测
- **补充：原因与规避（`tool/reference-v2`，2026-11-30）**：详见 `docs/eval/reference-table-v2.md` 第 1 节。
  - 量化（生产配置，两份语料 125 根（恢复语料另有 1 根导入失败），不限时）：并行度 1 跑两遍逐字相同；并行度 4 跑三遍，两份语料各只有 1 根节点数变（社区 `q001-q09` 与并行度 1 差 5 个节点、另 4 遍里出现 190495 / 190496 / 190501 三个值；恢复 `q001-q04` 三遍三个值 324936 / 324939 / 324942），动作序列与 v2 全部相同。其它配置的对照里，关掉全部加速开关（`accelerations` 全 false）后恢复语料 `q001-q09` 在并行度 4 下两个值 99969 / 105823（差 5.9%），动作仍相同。不是节点上限造成的：受影响的根 `termination` 都是 `None`。
  - 定位（对照实验，用临时改过内核的二进制，**未提交**）：并行波次里两处**不是结果中性**的记忆缓存。① 回合边界推演缓存 `TurnRolloutCache`（`sts2-search/src/coordinator.rs` 6008、6781 行传入；`sts2-search/src/rollout.rs` 约 5043–5100 行按 `pnode.state_hash`（`hash_canonical_key`，规范化键）查、5116 / 5163 行写）；② 选择探针缓存 `ChoiceProbeCache`（`rollout.rs` 约 724–815 行；并行时每个工作线程另有 L1，`coordinator.rs` 约 5028 行 `use_l1_probe = dop > 1`；单线程走 `SingleThread`（`coordinator.rs` 4035 行），并行走 `Shared`（4218 / 4252 / 4320 行）；探针里还有按规范化键查「下一回合」结果再加本路径步数修正的钩子，`rollout.rs` 约 4313–4321、4591、4648 行）。命中时拿到的是「同键的另一个节点」算出的值，与重新计算不完全相同——关掉两处缓存后同一根的节点数也变了（`q001-q04` 324939 → 324979，`q001-q09` 190501 → 190521），说明命中会改变结果。于是缓存里先有谁决定结果：并行时由线程时序决定（重复运行会变），L1 与共享表的结构也和单线程不同（并行度 1 与 4 稳定地差几个节点）。实测：只关推演缓存，`q001-q04` 并行度 4 五遍都稳定在 324939（与并行度 1 相同），`q001-q09` 仍是并行度 1 的 190501 对并行度 4 的 190496；两处都关，两根在并行度 1 与 4（各 4 遍）下逐字相同。样本只有这两根。
  - 修复建议（只建议）：让缓存结果中性——键用精确状态哈希并只存与路径无关的量（步数修正等在取出后按本节点重算），或者在每个波次开头冻结一份只读快照、波次内不写、波次末按任务序号确定地合并写入（与 `FrozenIncumbentBound` 的做法相同），并行时不用 L1 或让 L1 只读快照。改完加一条「生产配置并行度 1 与 4 逐字相同」的回归（这两根）。
  - 规避：要逐字可复现（`sts2 compare --exact` 验收、建参照表、对拍回归）一律 `--dop 1`，同时跑多根用 `--jobs`；开了 `useBeamWidthPortfolio` 的配置（生产配置、自适应分级）实测受影响，其它配置在样本里没出现但机制相同，同样不保证。`sts2 compare --exact` 在任一边并行度大于 1 时提示。影响判断不变：差异只在节点数，125 根里没有出现动作或成绩变化（关掉全部加速开关的对照里也只是节点数）。
- **修复**：`search/dop-determinism` 分支 8a53c1c、b15618c、701ba57。命中值与重算不同的具体原因：两处缓存按规范化键查，键与牌柄号无关，而推演选牌（`pick_rollout_choice`）在品质相同的候选之间按牌柄号决胜，同键局面推演结果可以不同。改成波次 / 推演批内只读、新结果先进每任务的暂存区、批末按任务序号确定地写入（并行度 1 也走同一套），去掉每线程 L1；缓存淘汰游标在每次清空时归零。不限时下任意并行度结果逐字相同、与并行度 1 相同；并行度 1 在社区 64 根上只有 2 根节点数变、动作与成绩不变。见 `docs/search/dop-determinism.md`

### 「达到可接受掉血就停」不检查战斗中回血 has_reached_acceptable_battle_hp_loss（搜索）

- **Rust 位置**：`sts2-search/src/coordinator.rs:8131-8166`（波内判定）、8188-8208（自适应各级提前退出）；对比 8210-8221 `can_finish_target_portfolio` 多了 `cert.healing_certified && out.recovered_hp == 0`
- **Rust 值**：只看本场累计受伤 ≤ `acceptable_battle_hp_loss`（生产 0）、未付费用药等，不看能否在战斗中回血、最大生命是否减少；满足即停止本段并跳过后续加宽
- **原版值**：不是原版行为问题；按求解目标 V（用终局生命），根上生命未满且有战斗中回血时，零受伤不等于 V 最优
- **影响判断**：不确定。条件读码确认；社区 64 场里 3 场 HpTarget 终止，用往牌组加 NotYet 的方式构造实例 3 次都因抽牌次序改变而没有触发（实测），未证明语料里发生过
- **来源**：现任解剪枝分析，2026-11-30；见 `docs/search/bound-pruning.md` 1.6
- **修复**：`search/truncation` 分支 ff09e3a：两个判定另要求 `RootEvalBaseline::hp_target_heal_ok`（战斗中不可能回血——闭包证明成立且没有回血或未知生成来源——或终局已满血；并且最大生命不比开战少）。两份语料调试集 66 根（15 万 / 30 万，r0 / r3）胜负与 v2 逐根不变，主求解受影响 3 根次（开战未满血、零受伤即停的根改为继续搜，没找到回血路线），节点 +1%–3%；见 `docs/search/search-truncation.md`

### 胜利后只再搜 4 回合的截断（搜索）

- **Rust 位置**：`sts2-search/src/coordinator.rs:6168-6176`、6727-6735、6945 起（`turn_cap = win_turn + 4`，干净零代价时 +1）
- **Rust 值**：找到 V 最好的胜利后，超过其结束回合 4 回合的分支全部停止展开，与上界无关
- **原版值**：不是原版行为问题；V 不惩罚回合数（只作平局键），更慢但掉血更少的路线可能更好
- **影响判断**：不确定。没有策略开关，不改内核无法对照
- **来源**：现任解剪枝分析，2026-11-30；见 `docs/search/bound-pruning.md` 1.7
- **修复**：`search/truncation` 分支 58164b0：截断合成 `past_post_victory_turn_cap`，非干净胜利的「再搜几回合」改为策略键 `postVictoryExtraTurns`（默认 4，行为不变）。归因实验：去掉截断（键设 99）后两份语料调试集 66 根在 15 万、30 万下 r0 与 r3 的胜负、v2、最终动作逐根相同，节点 ×1.23–1.25——这条截断在语料上没有损失，默认值不放宽；见 `docs/search/search-truncation.md`

### 自适应分级只认束宽 96 / 节点上限 150000 coordinator.rs solve_beam_or_portfolio（搜索）

- **现象**：`is_default_adaptive_profile = beam_width == 96 && max_expanded_nodes == 150_000`，只有这一组走三级档（96 / 240 / 320，累计 15 万 / 32 万 / 50 万）；其它值第 3 级永远不跑，上限 150001、30 万、200 万反而比 15 万差（调试集不重解遗憾 337.15 对 255.10）。见 `docs/search/node-cap-analysis.md`
- **修复**：`search/adaptive-tiers` 分支 5a58093、8877b9a、87c55d9、efec5ab：各级参数由 `adaptive_tier_plan` 按比例计算（束宽 96 且上限 ≥ 15 万时前三级与原默认档逐字相同），总预算 = maxNodes × 10/3，第 3 级之后按剩余预算追加更宽的级。生产配置结果逐根不变，调试集遗憾随上限单调不升；见 `docs/search/adaptive-tiers-fix.md`

### 射击牌进入战斗牌堆时自动补箭位 CardPile.AddInternal（机制）

- **Rust 位置**：`sts2-kernel/src/commands/arrow.rs:9` 的 `gain_arrow_slot` 是唯一的加箭位入口，唯一调用者是 Quiver（`sts2-content/src/cards/fool.rs:1048`）；牌入堆的路径里没有对应逻辑
- **Rust 值**：非愚者角色（`BaseArrowSlotCount == 0`）牌组里有射击牌时，`player.arrows` 始终为空，之后打出的射击牌没有箭可射
- **原版值**：`CardPile.AddInternal`（`MegaCrit.Sts2.Core.Entities.Cards/CardPile.cs:106-111`）在战斗进行中，一张带 `CardTag.Shoot` 的牌加入任一战斗牌堆、角色基础箭位为 0 且当前没有箭位时，调用 `ArrowCmd.GainArrowSlot` 补一个 Retrieved 箭位。回合结束弃手牌、Reboot 洗回手牌等逐张入堆都会触发
- **影响判断**：会改变战斗结果。锁步对拍连走模式实测 3 次实质发散都由它引起：Defect 打 Reboot 后打出 Trick Shot（`f02-s008`）、Regent 结束回合后打出 Blossom Shot（`f09-s015`）、Necrobinder 打出 Scourge 后打出 Foolish Shot（`f10-s014`）；原版射出箭、怪物掉血并获得 ImpaledPower，Rust 都没有。逐步对齐模式看不到，因为每步都把真游戏的箭位导入了
- **来源**：`tools/lockstep-host` 连走对拍 2026-11-30，复现包 `target/lockstep/fr-fight-20/repro/subst/creatures._.currentHp/f02-s008/`；见 `docs/fidelity/lockstep-freerun.md` G 类
- **修复**：c59abe3，`commands/arrow.rs` 新增 `gain_arrow_slot_if_shoot_card_entered`，在 `add_card_to_pile_at_with_tables`、`card_pile.rs` 的同步移动、洗牌、抽牌各入堆点调用

### 护臂（官方中文名未核对） Vambrace（遗物）

- **Rust 位置**：`sts2-content/src/relics/batch_n_z.rs:503` 的 `get_card_handle`（同文件 `:3423` Vambrace 的 `ModifyBlockMultiplicative` 读它）；空柄来源是 `sts2-kernel/src/snapshot.rs:623` 的 `"CardHandle" => FieldValue::CardHandle(dto.int_value.unwrap_or(0))`
- **Rust 值**：从抓取状态导入时，`Vambrace._triggeringCard` 为空（抓取器写 `{"kind":"CardHandle"}`，没有 intValue），被导入成柄 0；`get_card_handle` 不检查 `> 0`，于是返回 `Some(CardHandle(0))`，`triggering.is_none() || triggering == card_source` 不成立，倍率为 1，本场第一次用牌获得的格挡没有翻倍。同一个 getter 还被 `UnsettlingLamp._triggeringCard` 使用（`:3320` 起，读码，未实测）。`relics/batch_a_m.rs:460` 和 `powers/batch_n_z.rs:1386` 的同类 getter 都带 `if *h > 0` 守卫，没有这个问题
- **原版值**：`Vambrace.ModifyBlockMultiplicative` 在 `TriggeringCard == null` 时返回 2（`BeforeCombatStart` 会把它置为 null）
- **影响判断**：会改变战斗结果。锁步对拍实测（`sweep_010_necrobinder_standard_louse_progenitor_normal` 第 5 步，打出 WahCho+）：原版玩家格挡为 8，Rust 为 4。只要求解根是从游戏中途抓取的状态导入的就会触发，模组的游戏内 Rust 求解路径就是这样；Rust 自己从开战推进时，字段是缺失的，不受影响
- **来源**：`tools/lockstep-host` 锁步对拍 2026-11-30，复现包 `target/lockstep/m3-20/repro/player.block/`；见 `docs/fidelity/lockstep.md` J 类
- **修复**：a17480b，导入时把没有 intValue 的 `CardHandle` 私有字段（C# 的 null）当作字段缺失，与内核里 `remove_field` 表示空引用一致；`get_card_handle` 的另一个使用者 UnsettlingLamp 随之修正

### 压缩 Compact（卡牌）

- **Rust 位置**：`sts2-content/src/cards/defect.rs:613` 的 `CardId::Compact` 臂，对每张状态牌单独调 `card_cmd::transform`（原位替换）
- **Rust 值**：手牌 [伤口, 打击, 压缩, …, 伤口] 变成 [燃料, 打击, …, 燃料]，新牌留在各自原位
- **原版值**：`Compact.OnPlay` 收集全部状态牌后一次调用批量 `CardCmd.Transform(list, null)`（`Compact.cs:46`）。批量版（`CardCmd.cs` 约 406-430 行）逐张取下标后立即移除原牌，后面的牌取到的是移除之后的下标，再按（牌堆、下标）升序插回，所以第二张以后的新牌位置前移
- **影响判断**：不确定。实测（50 场连走 `f17-s038`，愚者，压缩+）：原版手牌 `[…, FUEL+, MY_SHINIES+, FOOLISH_SHOT, FUEL+, DEFEND_FOOL, …]`，Rust 为 `[…, FUEL+, MY_SHINIES+, FOOLISH_SHOT, DEFEND_FOOL, FUEL+, …]`。牌的集合相同，只是手牌顺序不同；之后按手牌位置取牌的效果与对拍的手牌下标会受影响，这一场后续结局一致
- **来源**：`tools/lockstep-host` 连走对拍 2026-11-30，复现包 `target/lockstep/fr-fight-50/repro/subst/player.hand___.cardId/f17-s038/`；读码见 `docs/fidelity/lockstep-freerun.md` G 类
- **修复**：ab3ed18，`commands/card.rs` 新增 `transform_batch_with_upgrade`，照原版批量 `CardCmd.Transform` 先逐张记下标并移除、再按（牌堆、下标）升序插回；Compact 改用它，燃料+ 在入堆前升级

### 星费修正钩子 ModifyStarCost（钩子）

- **Rust 位置**：`sts2-kernel/src/hooks.rs:5571` `modify_star_cost_in_combat_unchecked_active`（以及 `:5603` 的外层）
- **Rust 值**：没有星费的牌（原始星费 -1）也会交给监听者修改，辉煌围巾（BrilliantScarf，`relics/batch_a_m.rs:1494`）、虚空形态之力把它改成 0
- **原版值**：`Hook.ModifyStarCost`（`Hook.cs:2117-2122`）在 `originalCost < 0` 时直接返回原值，不调用监听者
- **影响判断**：大概率无影响。Rust 读 `resolve_star_cost` 的 5 处（`engine.rs:886`、`commands/autoplay.rs:42`、`relics/batch_a_m.rs:919`、`potions/mod.rs:644`、`sts2-search/src/por.rs:290`）都取 `max(0)` 或判断 `> 0`，-1 与 0 结果相同。实测（`f09-s010`，辉煌围巾第 5 张）：手牌 8 张星费 Rust 为 0，原版为 -1，能量费两边都是 0
- **来源**：`tools/lockstep-host` 连走对拍 2026-11-30 的实际费用比较，复现包 `target/lockstep/fr-fight-20/repro/subst/player.hand___._实际费用_/f09-s010/`
- **修复**：060d376，`modify_star_cost_in_combat_unchecked_active` 开头加 `original_cost < 0` 时原样返回、不算修改；两个入口（`ordering::resolve_star_cost` 与 `engine.rs` 出牌判定）都经过它

### 自伤牌的伤害来源 Wither / Toxic / Burn / Decay / Regret（卡牌）

- **Rust 位置**：`sts2-content/src/cards/colorless_special.rs` 约 520-570 行，这几张牌回合末伤害自己时调 `damage::damage_targets(.., dealer=None, card=Some(card), ..)`
- **Rust 值**：伤害来源为空，`damageHistory` 里这条的 `dealerCreatureHandle` 为 null
- **原版值**：这几张牌都调 `CreatureCmd.Damage(ctx, Owner.Creature, DamageVar, this, null)`，该重载（`CreatureCmd.cs:100-102` → `:121`）把来源设为 `cardSource.Owner.Creature`，即玩家自己
- **影响判断**：不确定。`damageHistory` 里读 dealer 的两处（`cards/colorless_special.rs:1231`、`cards/regent.rs:577`）都要求承伤者是敌人，玩家自伤条目本来不会被选中，所以历史这一层无影响（读码）；伤害结算过程中按来源分发的钩子（如 `AfterDamageGiven(dealer)`）拿到的来源也不同，没有逐个核对。连走对拍里有这一处差异的步：20 场 21 步、50 场 56 步，均未引起实质发散
- **来源**：锁步对拍 2026-11-30（复现 `target/lockstep/m3-20/repro/damageHistory___.dealerCreatureHandle/f04-s007/`），连走对拍复核；见 `docs/fidelity/lockstep-freerun.md` B 类
- **修复**：45432e4，`colorless_special::on_turn_end_in_hand` 里 7 处自伤（BadLuck、Beckon、Burn/Decay 共用一臂、Infection、Regret、Toxic、Wither）与附魔 Corrupted 的 OnPlay 自伤，来源都改成玩家；原版这 9 处都走 `CreatureCmd.Damage` 的 cardSource 重载。RoyalPoison 原版显式传 null，保持为空

### 伤害记录的追加顺序 damageHistory（机制）

- **Rust 位置**：`sts2-kernel/src/commands/damage.rs`，转移部分先推入结果（`:684` 格挡前转移、`:770` Osty 等承伤），原目标最后推入（`:801`），再统一写进历史（`:804-822`）
- **Rust 值**：怪物攻击同时打到玩家和 Osty 时，历史里先记 Osty、后记玩家
- **原版值**：`CreatureCmd.Damage` 按 `DamageResults.AllResults()`（`DamageResults.cs:24-39`）的顺序追加：原目标、blockRedirect、preBlockRedirect、unblockedRedirect，即先记玩家
- **影响判断**：大概率无影响。Rust 里读 `damage_history` 的地方都只查存在或计数（`cards/ironclad.rs:292/304`、`relics/batch_a_m.rs:2064`、`cards/colorless_special.rs:1231`、`cards/regent.rs:577`、`state.rs:6003`），没有按顺序取值；只有搜索的打包/哈希（`sts2-search/src/packer.rs:3171`）按序序列化。连走对拍里这一类从未引起实质发散，对拍器已把 `damageHistory` 按多重集比较（`sts2-cli/src/canonical.rs`）
- **来源**：锁步对拍 2026-11-30（`m3-20` 的 `f04-s007`、`f04-s017`），连走对拍复核；见 `docs/fidelity/lockstep-freerun.md` B 类
- **修复**：88932ab，`damage_single` 写历史时先记原目标（压入顺序里总在最后），其余转移条目保持原序；返回给调用方与后续钩子的结果顺序未改

### 启迪 Enlightenment（卡牌）

- **Rust 位置**：`sts2-content/src/cards/colorless_special.rs:1030-1041`
- **Rust 值**：只对 `resolve_energy_cost`（含全局钩子）大于 1 的手牌设覆盖值 1，修正不是 reduceOnly
- **原版值**：`Enlightenment.OnPlay`（`Enlightenment.cs:16-25`）对全部手牌加 `SetThisTurnOrUntilPlayed(1, reduceOnly: true)`（升级版 `SetThisCombat(1, reduceOnly: true)`），不看当前费用
- **影响判断**：不确定。当前费用相同（锁步实测 `f03-s015` Patter 两边都是 1，只是 Rust 少一条修正），以下情形会分叉（读码推演，未实测）：升级版打出时某牌本回合被临时降到 1，下回合原版仍为 1、Rust 回到原价；本地费用 2、全局钩子 -1 的牌被 Rust 跳过；之后基础费用被抬高时原版仍封顶 1
- **来源**：锁步对拍 2026-11-30 C 类复现（`m3-20` 的 `player.hand___.localEnergyModifiers` 包）读码复核；见 `docs/fidelity/lockstep-freerun.md` C 类
- **修复**：bb2dfcc，对全部手牌压入 reduceOnly 的绝对修正 1（升级 `SetThisCombat`，否则 `SetThisTurnOrUntilPlayed`），不再按当前费用筛选，也不写覆盖值字段；不再使用的两个覆盖辅助函数在 c89e929 删除

### 追命之刃 SeekingEdge（卡牌）

- **Rust 位置**：`sts2-content/src/cards/regent.rs:1459`，`CardId::SeekingEdge` 臂里 `apply_self_power(..., PowerId::SeekingEdgePower, if upg { 5 } else { 1 })`
- **Rust 值**：未升级施加 1 层 `SeekingEdgePower`，升级后 5 层
- **原版值**：`SeekingEdge.OnPlay` 固定施加 1 层（`PowerCmd.Apply<SeekingEdgePower>(..., 1m, ...)`），`OnUpgrade` 只把 `ForgeVar` 从 7 加到 11；Rust 的铸造值 7→11 正确
- **影响判断**：大概率无影响。`SeekingEdgePower` 自身没有任何钩子，`StackType` 为 Single，原版注释写明它只供 SovereignBlade 检查「有没有」（`SovereignBlade` 里 `HasPower<SeekingEdgePower>()` 决定单体还是全体）；Rust 里读它的两处都在 SovereignBlade（`sts2-content/src/cards/colorless_special.rs:2240` 判存在、`:4044` 判 `amount > 0`），也只看有无。差别只体现在层数显示、状态快照和以层数为键的去重上；若有别的效果按 buff 层数通算（本次没发现），才会改变结果
- **来源**：`tools/check_card_numbers.py` 升级数对检查，2026-11-30 人工复核；见 `docs/fidelity/numbers-audit.md`
- **修复**：f86fc2f，施加层数固定为 1，铸造 7/11 不变。数值审计脚本 `tools/check_card_numbers.py` 对这张牌的输出会随之变化，属预期

### 幽灵种子（官方中文名未核对） GhostSeed（遗物）

- **Rust 位置**：`sts2-content/src/relics/batch_a_m.rs:2471`，`RelicId::GhostSeed` 臂只处理 `HookSlot::AfterRoomEntered`；掩码（生成表）含 `AfterCardEnteredCombat`，但没有对应处理代码
- **Rust 值**：只在开战时给手牌、抽牌堆、弃牌堆、消耗堆、打出区里的基础打击 / 防御加虚无；战斗中途进入战斗的牌不处理
- **原版值**：`GhostSeed.AfterRoomEntered` 处理开战时的全部牌，另外 `GhostSeed.AfterCardEnteredCombat` 让战斗中途进入战斗、本地关键词里没有虚无的基础打击 / 防御获得虚无
- **影响判断**：大概率无影响。复制牌会带上原牌的虚无，v0.114.0 里也没找到在战斗中新生成基础打击 / 防御的效果；只有先去掉某张打击 / 防御的虚无、再让它的复制品进入战斗这类组合才会出现差别
- **来源**：`tools/audit_hooks.py` 钩子覆盖对照，2026-11-30 人工复核；见 `docs/fidelity/hooks-audit.md`
- **修复**：d38c71a，GhostSeed 臂补上 `AfterCardEnteredCombat`：本地关键词没有虚无的基础打击/防御照原版 `AddKeyword` 加虚无（本地、外加集合加入，外部移除集合去掉）。开战时的 `AfterRoomEntered` 分支未改

### 伤害结算后钩子的遍历顺序 CreatureCmd.Damage（机制）

- **Rust 位置**：`sts2-kernel/src/commands/damage.rs` 的 `damage_single` 压入结果的顺序（preBlock 转移、Osty 等承伤、原目标），`damage_targets_with_hook_mode_into` 随后按这个顺序依次调 `after_block_broken` / `after_current_hp_changed` / `after_damage_given` / `after_damage_received`，结果也按这个顺序返回给调用方
- **Rust 值**：有转移时先对转移承伤者、后对原目标触发结算后钩子
- **原版值**：`CreatureCmd.Damage` 把 `DamageResults.AllResults()`（原目标、blockRedirect、preBlockRedirect、unblockedRedirect）依次加入 `results`，结算后钩子按这个顺序遍历，即先原目标
- **影响判断**：不确定。只在一次伤害被 Osty 等转移、且结算后钩子之间有顺序依赖时才会不同；没有逐个核对监听者。修伤害记录顺序（88932ab）时只改了历史、没动这里，因为结果顺序还被调用方使用
- **来源**：修复「伤害记录的追加顺序」时读码，2026-11-30；见 `docs/fidelity/fork-fixes-round1.md`
- **修复**：7817b40，`damage_single` 照 `AllResults()` 顺序压入（原目标、preBlock、unblockedRedirect），返回值、伤害记录与结算后钩子都按这个顺序；Omnislice 等取首条结果的读取方随之取到原目标，与原版 `FirstOrDefault` 一致

### 宠物承伤时缺少格挡转移条目 DamageResults.blockRedirect（机制）

- **Rust 位置**：`sts2-kernel/src/commands/damage.rs` 的 `damage_single`：目标是宠物（Osty）时用主人的格挡（`block_owner`），但只压入一条以宠物为承伤者的结果
- **Rust 值**：一条结果、一条伤害记录；`AfterBlockBroken` 等钩子只对宠物触发
- **原版值**：`CreatureCmd.GetDamageResults` 在 `target == creature3` 且承伤者不是格挡所有者（`target.PetOwner.Creature`）时另建 `blockRedirect`（承伤者为主人，`BlockedDamage`、`WasBlockBroken` 与原条目相同），随后写进伤害记录并参与结算后钩子
- **影响判断**：不确定。打 Osty 而格挡在玩家身上时，原版多一条玩家的记录、多对玩家触发一次结算后钩子（如 `AfterBlockBroken(玩家)`）；读码，未实测
- **来源**：修复「伤害记录的追加顺序」时读码，2026-11-30；见 `docs/fidelity/fork-fixes-round1.md`
- **修复**：318d9c2，承伤者就是宠物目标、格挡所有者是主人时，紧跟原条目另压一条 blockRedirect（承伤者与原目标都是主人，未格挡 0，格挡伤害与破甲标志同原条目，IntendedHpLoss 取原条目溢出伤害），进入返回值、伤害记录与结算后钩子；快慢两条路径都补上

### 虱群之母（官方中文名未核对） LouseProgenitor 的 Curled（怪物）

- **Rust 位置**：`sts2-content/src/powers/batch_a_m.rs` `PowerId::CurlUpPower` 的 `AfterCardPlayed` 臂；`sts2-content/src/monsters/act2.rs:56` 的 `set_monster_bool` 写在 `private_fields`
- **Rust 值**：CurlUpPower 触发（加格挡并移除）时不设 `LouseProgenitor._curled`；只有 CURL_AND_GROW_MOVE 会设，且写在私有字段
- **原版值**：`CurlUpPower.AfterCardPlayed` 加格挡后 `louseProgenitor.Curled = true`；抓取器把它导出在 `setupFields`
- **影响判断**：大概率无影响。原版 `Curled` 只决定 WebMove / PounceMove 开头是否播放展开动画与音效（`LouseProgenitor.cs` 89-93、113-117 行），不影响数值。锁步连走里表现为 `setupFields/privateFields.LouseProgenitor._curled` 未分层差异（f10，最终 50 场 24+17 步），从未伴随实质发散
- **来源**：本轮锁步终态复核（`target/lockstep/fork-final-fight-50/repro/other/creatures._.monster.setupFields.LouseProgenitor._curled/f10-s005/`），2026-11-30
- **修复**：67271f3，核实原版只有 WebMove / PounceMove 的展开动画读它，无数值影响；仍按原版补齐状态：卷曲之力触发与 CURL_AND_GROW 置 true、WEB_CANNON / POUNCE 开头置 false，记在 setupFields（与抓取器一致，false 时不写）。锁步里两类 `_curled` 差异消失

### 命令行场景建局没有愚者的基础箭位 sts2 new / bench（命令行）

- **Rust 位置**：`sts2-cli/src/scenario.rs:277` `arrows: Vec::new()`；内核 `CombatEngine::start_combat` 也不按 `base_arrow_slot_count` 建箭位（内核自带测试都是手工补的）
- **Rust 值**：从场景文件建局的愚者开战时 0 个箭位
- **原版值**：`PlayerCombatState` 构造时按 `Character.BaseArrowSlotCount` 调 `GainArrow`，愚者为 1
- **影响判断**：会改变战斗结果（读码推断，未实测），但只影响命令行场景建局的愚者：开局没箭可射。射击牌入堆补位（c59abe3）照原版只对基础箭位为 0 的角色生效，补不上愚者。社区语料 64 根与 3 个合成场景里没有愚者，所以本轮语料不受影响；从抓取状态导入（模组与锁步）时箭位照抄，不受影响
- **来源**：修复射击牌补箭位时读码，2026-11-30；见 `docs/fidelity/fork-fixes-round1.md`
- **修复**：95c3c90，`scenario.rs` 建局按 `base_arrow_slot_count()` 建 Retrieved 箭位（内核 `start_combat` 未改；导入路径照抄箭位）

### 自动出牌 / 自动用药时遇到选择直接报不支持 CardAutoplayChoice / PotionAutoplayChoice（机制）

- **Rust 位置**：报错文本 `unsupported CardAutoplayChoice: <牌 ID>`、`projection_unsupported`（PotionAutoplayChoice）；具体抛出点未定位
- **Rust 值**：被自动打出的牌或自动使用的药水需要玩家做选择时，内核返回「不支持」，整次求解失败
- **原版值**：原版会弹出选择（或按规则自动选），战斗照常进行；原版的确切行为尚未对照源码核实
- **影响判断**：会改变战斗结果（求解直接失败）。实测：社区语料 `q011-o046-regent-test-subject-boss` 在自适应分级策略下报 `unsupported CardAutoplayChoice: CARD.GLIMMER`（默认单束宽策略不触发）；求解器对比的 50 场随机阵容里有 2 场因 PotionAutoplayChoice 不支持，Rust 没给出路线，游戏内会回退到 C# 求解
- **来源**：`docs/search/policy-lab.md`、`docs/eval/versus.md`，2026-11-30 实测；尚未读源码归因
- **修复**：原版 `CardCmd.AutoPlay` / `CardPileCmd.AutoPlayFromDrawPile` 把 choiceContext 原样传给被打出的牌，选择照常由玩家做。三处抛出点分别修：ac9592c 显灵 Eidolon、2d71fb0 抉择 DecisionsDecisions（改为一次交给 `autoplay::from_cards`，停在选择上时剩余牌记进 AutoPlayResume）；08d89cd 蒸馏混沌 DistilledChaos（`use_potion` 在内层留下待选项时补一帧 `PotionUseResume { resume_step: u8::MAX }`，选完再收尾）。实测 q011-o046 自适应束宽 90 由报错变为胜、折算 49

### 出牌序号的编号基准（`first{Wah,Cho,Ki}PlayOrdinalThisTurn`、`semanticHistory.cardBlockGains[].playOrdinal`）

- **抓取器**：按整场战斗、本玩家的 CardPlayStarted 从 1 编号（`upstream/CombatSolver/src/Runtime/InCombatLiveStateCapturer.cs:675-694`、`:739-741`、`:760-766`、`:801`）
- **Rust**：按本回合编号，`play_ordinal = card_plays_started_this_turn + 1`（`sts2-kernel/src/engine.rs:1129`），回合开始清零（`:2833`、`:2841-2843`）；导入时原样照抄抓取器的值（`snapshot.rs:1292`、`:1424-1428`）
- **原版**：不用序号，比较 CardPlay 对象引用（`MelodyCmd.cs:48-56` 的 `IsFirstPlayThisTurn`；`UnmovablePower.cs:35-37`）
- **读取方**：`sts2-content/src/powers/batch_n_z.rs:5830`（SongPath/Cho）、`:6780`（Tune/Ki）、`:6907`（ViolentChord/Wah）作相等比较；`:6855-6867`（Unmovable）按序号排除与去重
- **影响判断**：会改变战斗结果，但只在「第 2 回合起、本回合已打出首张旋律牌之后、从抓取状态导入」时：整场序号可能与之后某张牌的回合内序号相撞。合成实测（`target/lockstep/fr-a-synth/`，基于真实抓取 `f17-s016` 加一层 ViolentChordPower 5）：`firstWah` 取整场写法的 2 时，再打一张哇（Wah）触发 5 点伤害（恐怖鳗 52→47）；取回合内写法的 1 时不触发（52）。Rust 从开战自己推进、或在回合开始导入时都不会错（连走对拍 70 场实测记账层有差异、实质层从未因此发散）
- **来源**：连走对拍 2026-11-30；见 `docs/fidelity/lockstep-freerun.md` A 类
- **修复**：148ab14，内核改按整场编号（`PlayerCounters::last_started_play_ordinal` = 整场已结束 − 本回合已结束 + 本回合已开始），与抓取器一致，导入无需换算；对旧的按本回合编号的 Rust 文件也不会相撞。合成复现 wholefight2 不再误触发（恐怖鳗 52）；锁步 step 20 场有差异的步 65 → 17、fight 50 场 579 → 216，序号类全部消失

### 循环里逐张自动出牌遇到嵌套选择 ChoChorus / BeatDown / Catastrophe / TheFool（机制）

- **Rust 位置**：`sts2-content/src/cards/fool.rs` `CardId::ChoChorus`（循环里 `if state.pending.is_some() { break; }`）；`sts2-content/src/cards/colorless_special.rs` 的 BeatDown、Catastrophe、TheFool 臂（循环里逐张 `let _ = autoplay::from_cards(.., &[牌], ..)`，不检查待选项）
- **Rust 值**：被自动打出的某张牌停在选择上后，ChoChorus 直接跳过其余该打的牌；另外三处会在待选项尚未处理时继续自动打下一张，下一张若也要选择会覆盖 `state.pending`（读码推断，未构造实例）
- **原版值**：逐张 `await CardCmd.AutoPlay(choiceContext, ..)`，每张的选择处理完才打下一张，其余牌照常打出
- **影响判断**：不确定。只在这几张牌自动打出的牌本身需要选择时才出现；本轮的语料与对拍里没有观察到。做法可照显灵（ac9592c）：一次把全部牌交给 `autoplay::from_cards`，由 AutoPlayResume 续行
- **来源**：第二轮修复 A 组排查自动出牌调用方时读码，2026-11-30；见 `docs/fidelity/fork-fixes-round2.md`
- **修复**：ddb5a64，ChoChorus 一次交给 `autoplay::from_cards`；BeatDown 停在选择上时把已选定的剩余牌插一帧 AutoPlayResume；Catastrophe、TheFool 用内核新增的 `CardPlayOutcome::resume_after_nested_step` 续行（内层选完回到本牌继续，剩余次数编码在续行步里）。构造了实例（两张头槌 / 两张奇之咏），修复前只问一次选择、有牌卡在结算牌堆或留在手里

### 卫队（官方中文名未核对） Guards（卡牌）

- **Rust 位置**：`sts2-content/src/cards/regent.rs:1046` `CardId::Guards => Ok(CardPlayOutcome::default())`
- **Rust 值**：打出后什么都不做：不问选择，手牌不变
- **原版值**：`Guards.OnPlay` 用 `CardSelectCmd.FromHand`（0..999999999 张）让玩家选手牌，每张 `CardCmd.Transform` 成 `MinionSacrifice`，升级版的 Guards 把生成的牌再升级
- **影响判断**：会改变战斗结果。C# 路线里 4 场（`Q003-O007`、`Q008-O033`、`Q012-O055`、`Q014-O061`）打了卫队，Rust 回放从那一步起手牌不同、后续动作走不通；Rust 搜索也看不到这张牌的价值
- **来源**：C# 老师路线在 Rust 内核上回放，2026-11-30；见 `docs/eval/csharp-teacher.md` 第 2 节
- **修复**：c117d51，照原版 FromHand(0..N) 选手牌、逐张 `transform_with_upgrade` 成 MinionSacrifice（升级版生成升级的）

### 丰饶（官方中文名未核对） Abundance（卡牌）

- **Rust 位置**：`sts2-content/src/cards/colorless_special.rs:620–640`
- **Rust 值**：生成 3 张升级的能力牌，直接把第 0 张（本回合免费）加进手牌，其余两张移出；没有选择
- **原版值**：`Abundance.OnPlay` 生成 3 张、全部升级后 `CardSelectCmd.FromChooseACardScreen` 让玩家选 1 张，选中的本回合免费、加入手牌
- **影响判断**：会改变战斗结果。`Q013-O058`：C# 选 `DEMON_FORM+1`，Rust 只能拿到 `BARRICADE+1`；Rust 自己的路线也因此被 Materializer 拒绝（HotKernel 要一次 `GeneratedCard` 选择，Rust 轨迹里没有）
- **来源**：同上，第 2 节与第 4.2 节
- **修复**：81955cb，照发现 Discovery 做候选与续行，FromChooseACardScreen 不可跳过（min 1）

### 战斗是否正在结束不看「阻止战斗结束」钩子 hooks::is_ending / is_over_or_ending（机制）

- **Rust 位置**：`sts2-kernel/src/hooks.rs:1533–1541`（`is_over_or_ending` / `is_ending` 只看 `has_lost`、`battleworn_dummy_timed_out`、`has_won_raw`）；`sts2-content/src` 里有 50 处调用这两个未检查版本（`grep -rn "hooks::is_ending(\|hooks::is_over_or_ending(" sts2-content/src`），如全息影像 `cards/defect.rs:1035`、预思 `cards/colorless_special.rs:2738`。同文件已有看钩子的 `is_ending_checked` / `is_over_or_ending_checked`
- **Rust 值**：主要敌人全部生命 ≤ 0 时即视为「正在结束」，即使有 `ShouldStopCombatFromEnding` 为真的能力（试验体复活 `AdaptablePower`、瀑布巨人 `SteamEruptionPower`、寄生蛙 `InfestedPower`、`SurprisePower`、`StockPower`）；这期间的选牌、后续效果被跳过
- **原版值**：`CombatManager.IsCombatEnding`（`IsEnding` 的实现）在没有活着的主要敌人时还要问 `Hook.ShouldStopCombatFromEnding`，为真则不算正在结束；`CardSelectCmd.FromCombatPile` 等按 `IsEnding` 判断
- **影响判断**：会改变战斗结果。实测：`Q012-O054`（试验体第一阶段刚死）全息影像不让选牌回手（C# 路线走不通）、预思不让选牌放回（Rust 自己的路线被 Materializer 拒绝）。推断同源但没逐步追到判断处：`Q006-O022` 瀑布巨人「死」后不执行 `ABOUT_TO_BLOW_MOVE`/`EXPLODE_MOVE`、战斗不结束（见下一条）
- **来源**：同上，第 2 节与第 4.2 节
- **修复**：6c6174d，content 与内核命令里 56 处换成 `_checked` 版本，相关函数补 content 参数；未检查版本只剩搜索侧 `por.rs` 在用（见新条目）

### 永恒牌在战斗中不能被变化 card_cmd::transform（机制）

- **Rust 位置**：`sts2-kernel/src/commands/card.rs:150`、`:208`、`:257`（三个变化入口都在牌带 `ETERNAL` 时报 `Eternal cards cannot be transformed.`）
- **Rust 值**：战斗中任何牌堆里的永恒牌（如进阶之灾）都不能被变化，选中即报错
- **原版值**：`CardModel.IsTransformable`：`!IsRemovable`（带永恒）时只在牌位于牌组（`PileType.Deck`）才返回 false，战斗牌堆里的永恒牌可以变化；冲锋 Charge 的 `CardSelectCmd.FromCombatPile` 也不过滤
- **影响判断**：会改变战斗结果。`Q013-O060`：C# 用冲锋把抽牌堆里的进阶之灾变成俯冲轰炸，Rust 回放在这一步报错；Rust 搜索里这类分支全部失败
- **来源**：同上，第 2 节
- **修复**：cfdca8c，新增 `card::is_transformable`（牌组里且带永恒才不可变化），三个变化入口与压缩 Compact 的过滤都改用它

### 瀑布巨人 WaterfallGiant 将爆后不爆炸（怪物，待核实）

- **Rust 位置**：`sts2-content/src/powers/batch_n_z.rs:1789–1797`（`trigger_waterfall_giant_about_to_blow`）、`sts2-content/src/monsters/act1.rs:2472–2487`（`ABOUT_TO_BLOW_MOVE` / `EXPLODE_MOVE`）、`:1362`（招式后继）
- **Rust 值**：`Q006-O022` 的 C# 路线上，巨人在第 12 回合敌人回合里死亡触发将爆（生命设为 999999999）后，招式日志直接记 `EXPLODE_MOVE`，没有执行 `ABOUT_TO_BLOW_MOVE`（蒸汽喷发 53 层一直不清），第 13、14 回合招式日志又记了 `EXPLODE_MOVE` 但没有造成伤害、巨人没死，战斗一直不结束
- **原版值**：`SteamEruptionPower.AfterDeath` → `WaterfallGiant.TriggerAboutToBlowState`：`SetMoveImmediate(AboutToBlowState, forceTransition: true)`，`ABOUT_TO_BLOW_MOVE` 必须先执行一次（记下伤害、移除蒸汽喷发），下一回合 `EXPLODE_MOVE` 攻击后自杀；HotKernel 的结算与此一致（第 14 回合打 32 后战斗胜利）
- **影响判断**：会改变战斗结果（Rust 认为战斗不会以巨人自爆结束）。归因没有追完：推断与上一条（未检查的「正在结束」判断跳过了它的回合）同源，也可能是招式后继在敌人回合中途被改写；需要逐步打印 Rust 敌人回合内的判断再定
- **来源**：同上，第 2 节
- **修复**：887729b。核实为内核行为差异，与「阻止战斗结束」无关：巨人在自己的踩踏里被打死，死亡钩子强制换成 ABOUT_TO_BLOW 后，act1 招式收尾无条件把 `next_move_can_transition_away` 置 true，回合末便跳到 EXPLODE。改为只在当前状态仍是刚执行的招式时才置可离开（原版 `MoveState._performedAtLeastOnce` 属于刚执行的招式）

### Rust 搜索单个动作的执行没有时间/步数上限（搜索）

- **Rust 位置**：`sts2-search/src/coordinator.rs:6145`、`:6199`（只在回合层、波次之间检查时限）、`:6448–6452`（工作线程循环只看取消），`:3715` `execute_action_from_parent`；`sts2-ffi/src/host_wire.rs:1747`
- **Rust 值**：`Q010-O041` 的生产请求（30 秒预算、整体超时 35 秒）一个出牌动作执行一分多钟不返回，进程不退出；不限时求解永远不结束
- **原版值**：不是原版行为问题；游戏内桥接超时后回退 C#，但 Rust 线程继续占一个核
- **影响判断**：不改变战斗结果，影响游戏内可用性（该场永远回退 C#、后台空转）；见第 4.1 节
- **来源**：本次对比与复现，2026-11-30
- **修复**：7b62ca4。原版核实：卡住的分支是掠夺 Pillage 的 do/while 抽牌 + HellraiserPower 自动打出抽到的打击，攻击 0 伤害、弃牌堆不断洗回；原版这条连锁同样没有上限，内核行为与原版一致。内核加单个动作内自动出牌 1000 次的保险上限（超过报 InvalidAction、搜索丢弃分支）；束搜索加时限看门狗，波次内工作线程到点不再展开。q010-o041 生产请求由挂住变为 2.1 秒返回

### 怪物招式收尾无条件置「可离开」 act2 / act3_shared monster_perform_move（机制）

- **Rust 位置**：`sts2-content/src/monsters/act2.rs` 约 1085 行、`sts2-content/src/monsters/act3_shared.rs` 的招式收尾（`m.next_move_can_transition_away = true`）
- **Rust 值**：招式执行完一律置可离开，即使招式途中被 SetMoveImmediate 强制换成了「必须先执行一次」的状态
- **原版值**：`MoveState.PerformMove` 只给刚执行的招式置 `_performedAtLeastOnce`，被强制换入的新状态能否离开由它自己的 `MustPerformOnceBeforeTransitioning` 决定
- **影响判断**：不确定。act1 的同一问题让瀑布巨人不爆炸（第三轮 887729b 只改了 act1）；act2 / act3 里有没有「招式途中被强制换成必须执行一次的状态」的怪物没有逐个核对（读码推断，未构造实例）
- **来源**：第三轮修复瀑布巨人时读码，2026-11-30；见 `docs/fidelity/fork-fixes-round3.md`
- **修复**：不需要改（第四轮读码核实）。act2 / act3 的通用招式收尾（`act2.rs` 两处、`act3_shared.rs` 一处 `performed_first_move = true`）本来就不置 `next_move_can_transition_away`；无条件置位的只有 act2 的 STUNNED 分支（眩晕本身不会在执行中被强制换状态）与几个招式自己的臂（Decimillipede 的 DEAD / REATTACH、EyeWithTeeth / Parafright 的 REVIVE、TestSubject 的 RESPAWN），这些招式的动作里没有 SetMoveImmediate 一类的强制换状态（读码逐个看过），清单里「同 act1」的推断不成立。没有构造实例。见 `docs/fidelity/fork-fixes-round4.md` C 节

### 带扩展数据施加能力时不做守卫 power::apply_new_with_extension（机制；表现为射击牌打死目标后仍给死者挂 ImpaledPower）

- **Rust 位置**：`sts2-kernel/src/commands/power.rs:80` `apply_new_with_extension`（直接调 `apply_new`）；受影响调用者之一 `sts2-kernel/src/commands/arrow.rs` `impale_target_with_attack` / `impale_target_with_action`（约 110、196 行）
- **Rust 值**：跳过 `power::apply` 的三道守卫（战斗正在结束、目标已脱离或不在战斗中、`should_allow_hitting`）直接新建能力。射击牌（FoolishShot、HeavyShot、RepeatShot、DivineShot 等）这一击把目标打死后，死者身上仍被挂上 ImpaledPower 1（随后箭被取回，但能力留在死者身上）
- **原版值**：`ArrowCmd.ImpaleTarget` 用 `PowerCmd.Apply(...)`，它在 `!target.CanReceivePowers`（死亡后被移出战斗，`CombatState == null`）时直接返回；死者身上没有任何能力
- **影响判断**：不确定。死者身上的能力一般不再参与结算，但会被「遍历全部生物的能力」的效果或复活类机制看到；`apply_new_with_extension` 共 7 处调用，其余 6 处没有逐个核对
- **来源**：锁步对拍覆盖扩大（`docs/fidelity/lockstep-coverage.md`），2026-11-30；`--anchor fight` 中实质发散最多的一类。复现包 `target/lockstep/cov-sweep-4026-a/repro/subst/creatures._.powers___/f11-s006/`
- **修复**：d229981，`apply_new_with_extension` 补上原版 `PowerCmd.Apply(power, ...)` 的守卫（正在结束、数量 0、已脱离、ShouldAllowHitting）与叠加分支；不看 `contains_creature`（SurprisePower 给刚创建未加入的胖地精挂 HeistPower）。7 处调用者逐个对照：3 处穿刺在没挂上时照原版把箭取回并触发 AfterArrowDislodged（新增 `arrow::dislodge_orphan_arrow`），Misery、HeistPower、ImitationLearning 调用前已有等价判断

### 能量费用全局修正钩子缺「原费用 < 0 不修正」守卫 hooks::modify_energy_cost_in_combat（钩子）

- **Rust 位置**：`sts2-kernel/src/ordering.rs:58-64` `resolve_energy_cost` → `hooks::modify_energy_cost_in_combat`
- **Rust 值**：不可打出牌（基础费用 -1，实测 AscendersBane、Dazed、Decay）在有 TryModifyEnergyCostInCombat 监听者报告「已修改」时（实测出现于 BorrowedTimePower 在场时等），实际费用变成 `max(0, …)` = 0
- **原版值**：`CardEnergyCost.GetWithModifiers` 在 `_base < 0` 时直接返回 -1；`Hook.ModifyEnergyCostInCombat` 也在 `originalCost < 0m` 时不调监听者（Hook.cs:1637-1642）
- **影响判断**：不确定。可打出性另由关键词判断，多数读取方取 `max(0)`；与已修复的「星费修正钩子」是同一类缺口
- **来源**：锁步对拍覆盖扩大，2026-11-30；`player.{hand,draw}[*].(实际费用)` 类实质发散。复现包 `target/lockstep/cov-sweep-4026-a/repro/subst/player.draw___._实际费用_/f56-s006/`
- **修复**：3a0fa99，`modify_energy_cost_in_combat_cached_ready` 与 `_unchecked_active` 开头加 `original_cost < 0` 原样返回、不算修改

### Axebot（官方中文名未核对）重生时多消耗一次 Niche 随机数（怪物）

- **Rust 位置**：`sts2-content/src/monsters/act3_shared.rs` 约 602-629 行（`mid == MonsterId::Axebot` 且有 `_stockAmount` 设置时 `run_rngs.get_mut(RunRngType::Niche).next_int_range(0, 1)`）
- **Rust 值**：StockPower 让 Axebot 重生时，`create_monster_creature` 已按 Niche 掷过一次生命，招式初始化里又空掷一次，共 2 次
- **原版值**：`StockPower.AfterDeath` → `CreatureCmd.Add` → `CombatState.CreateCreature` → `SetUniqueMonsterHpValue` 只掷 1 次（`NextItem` / `NextInt` 各一次 `NextInt`）；实测真游戏 Niche 计数 +1，Rust +2
- **影响判断**：不确定。之后所有用 Niche 的结算（新生成怪物的生命、ToughEgg 孵化等）随机结果都会错开
- **来源**：锁步对拍覆盖扩大，2026-11-30；`runRngs.Niche.*` 类实质发散。复现包 `target/lockstep/cov-sweep-4026-a/repro/subst/runRngs.Niche.counter/f57-s021/`
- **修复**：7b5e009，删去 `monster_setup_for_combat` 里的空掷

### GigantificationPower（官方中文名未核对）不作用于奥斯提 Osty 发出的牌攻击（能力）

- **Rust 位置**：`sts2-content/src/powers/batch_a_m.rs` 约 3334-3375 行（`BeforeAttack` 要求 `info.attacker == creature`，`ModifyDamageMultiplicative` 要求 `dealer == Some(creature)`）
- **Rust 值**：Necrobinder 的 Osty 攻击牌（如 Rattle，`FromOsty`）攻击者是 Osty，不被认领：伤害不乘 3，能力也不消耗
- **原版值**：`GigantificationPower.BeforeAttack` / `ModifyDamageMultiplicative` 检查的是 `cardSource.Owner.Creature == Owner`（牌的主人），不看攻击者；Osty 的牌攻击照样 ×3 并在 `AfterAttack` 减 1 层
- **影响判断**：会改变战斗结果（实测一击 7 对 21）
- **来源**：锁步对拍覆盖扩大，2026-11-30。复现包 `target/lockstep/cov-sweep-4026-a/repro/subst/creatures._.currentHp/f70-s020/`
- **修复**：50a4d64，BeforeAttack / ModifyDamageMultiplicative 改看牌的主人（单人局即拥有者是玩家），后者去掉 dealer 条件、未认领时也 ×3，与原版一致

### SandpitPower（官方中文名未核对）归零后没有击杀玩家（能力，失效环节未定位）

- **Rust 位置**：`sts2-content/src/powers/batch_n_z.rs` 约 2017-2028 行（`on_after_removed` 的 SandpitPower 臂）与约 3912 行（`AfterSideTurnStartLate` 减层）
- **Rust 值**：TheInsatiable 的 SandpitPower 在敌方回合开始从 1 减到 0 被移除，但玩家没有被击杀，战斗继续（实测把同一状态单独 `step-host` 结束回合、或去掉其他能力后重跑，都不击杀）
- **原版值**：`SandpitPower.AfterRemoved` 在拥有者与目标都活着时 `CreatureCmd.Kill(玩家, force: true)`（及 Osty）；真游戏这一步战斗失败
- **影响判断**：会改变战斗结果（胜负不同）。Rust 代码里有对应的击杀逻辑，但这一步没有生效；读码没有找到是哪一环（钩子掩码、监听者资格、目标字段都看过，未用调试构建验证），**原因未定位**
- **来源**：锁步对拍覆盖扩大，2026-11-30；`(结局) live=Defeat rust=Ok` 类。复现包 `target/lockstep/cov-sweep-4026-b/repro/subst/_结局__live_Defeat_rust_Ok/-/f170-s032/`
- **修复**：cdf354f。失效环节（实测，复现包重放加临时打印）：减层、AfterRemoved、Target 字段都正常，击杀也调了，但药水栏的妖精瓶在 ShouldDie 里救活了玩家（57 → 0 → 33 = 110 × 30%）。原版用 `CreatureCmd.Kill(..., force: true)`，不问 ShouldDie。内核新增 `creature::kill_forced`（玩家死亡连带 Osty 也强制），Sandpit 改用它

### 痛击乱打 Thrash（官方中文名未核对）只认铁甲战士攻击牌的伤害（卡牌）

- **Rust 位置**：`sts2-content/src/cards/mod.rs:218` `card_thrash_damage_variable` 按牌的分区分派；只有 `ironclad.rs:1733` 的 `thrash_damage_variable` 列了牌，`silent.rs`、`defect.rs`、`regent.rs`、`necrobinder.rs`、`fool.rs`、`colorless_special.rs` 里的同名函数一律返回 0
- **Rust 值**：Thrash 消耗手里一张非铁甲战士的攻击牌（实测储君的 FallingStar，伤害 8）时，自身伤害加 0
- **原版值**：`Thrash.OnPlay` 读被消耗牌的 `CalculatedDamage` / `Damage` / `OstyDamage` 动态变量（不分角色），经 `Hook.ModifyDamage` 后加到自身伤害（实测 4 → 12）
- **影响判断**：会改变战斗结果（之后每次打出 Thrash 伤害都偏低；实测一次因此少打死一个敌人）
- **来源**：锁步对拍覆盖扩大，2026-11-30。复现包 `target/lockstep/cov-hr-4026-a/repro/subst/creatures._.monster/f27-s018/`（发散在第 18 步；第 2 步打出第一张 Thrash 起记账外的 `Thrash._damage` 私有字段就已不同）
- **修复**：941d8fc，新增生成表 `cards/thrash_vars.rs`（`tools/gen_thrash_vars.py` 从反编译源码生成，与铁甲战士手写表逐项一致）；非铁甲战士分区只手写 CalculatedDamage 的牌，战斗中会改写 Damage 的牌取比较值里的当前值

### 循环 LoopPower（官方中文名未核对）额外触发的充能球被动受触发次数钩子加成（能力）

- **Rust 位置**：`sts2-content/src/powers/batch_a_m.rs:4460` `orb::passive(state, content, 0, None, true)`
- **Rust 值**：最后一个参数（是否经 `ModifyOrbPassiveTriggerCount`）传 true；带 GoldPlatedCables 时，Loop 每次额外触发的首个充能球被动都再 +1 次
- **原版值**：`LoopPower.AfterPlayerTurnStart` 调 `OrbCmd.Passive(ctx, Orbs[0], null)`，`countAffectedByHooks` 默认 false，直接 `orb.Passive` 一次，不问触发次数钩子（对比 EmotionChip 显式传 true）
- **影响判断**：会改变战斗结果（实测等离子球 + Loop 2 + GoldPlatedCables：回合开始能量 Rust 13、原版 11）
- **来源**：锁步对拍覆盖扩大，2026-11-30。复现包 `target/lockstep/cov-syn-4026/repro/subst/player.energy/f31-s005/`
- **修复**：addf76d，`orb::passive` 最后一个参数改 false

### BladeSymphony（官方中文名未核对）空实现（卡牌，多人专属）

- **Rust 位置**：`sts2-content/src/cards/silent.rs:384` `CardId::BladeSymphony => Ok(CardPlayOutcome::default())`
- **Rust 值**：打出后什么都不做
- **原版值**：`BladeSymphony.OnPlay` 给同侧每个活着的玩家（`GetTeammatesOf` 含自己）各生成 `Cards` 张 Shiv 进手牌；单人时实测给自己 2 张
- **影响判断**：大概率无影响：这张牌是 `CardMultiplayerConstraint.MultiplayerOnly`，单人局正常拿不到（只在定向补漏强行塞进牌组时出现）
- **来源**：锁步对拍定向补漏，2026-11-30。复现包 `target/lockstep/cov-tgt1-4026/repro/subst/player.hand/f04-s000/`
- **修复**：9fc5132，拥有者活着时生成 2 张 Shiv 进手牌

### 抽牌堆选牌的候选次序 select_from_draw_pile / card_draw_sort_key（卡牌）

- **Rust 位置**：`sts2-content/src/lib.rs` 约 134 行（`card_draw_sort_keys = (meta.rarity as u32) << 16 | model_entry_sort_rank`）；使用者 `colorless_special.rs` 的 `select_from_draw_pile` / `sort_draw_candidates`，以及 `necrobinder.rs`、`regent.rs`、`potions/mod.rs` 里的同类调用
- **Rust 值**：候选按内核 `CardRarity` 的判别值排（None, Basic, Common, Uncommon, Rare, Curse, Status, Event, Ancient, Token, Quest），再按条目名、再按牌堆位置；不比较升级级数
- **原版值**：`CardSelectCmd.FromCombatPile` 在抽牌堆上 `orderby x.Rarity, x`：游戏 `CardRarity` 的声明顺序是 None, Basic, Common, Uncommon, Rare, Ancient, Event, Token, Status, Curse, Quest；`CardModel.CompareTo` 依次比 ModelId、升级级数、附魔、苦痛、费用、重放次数、变量值（OrderBy 稳定）
- **影响判断**：大概率无影响。候选集合相同，只是下标 → 牌的对应不同；上游接口按「牌 ID + 升级级数 + 出现序号」回传选择
- **来源**：转译审计扩大，2026-11-30；见 `docs/fidelity/transpile-all-cards.md`（Wish 8/120、Cleanse 2/120）
- **修复**：b5cd55a，排序键改为稀有度（游戏顺序）→ ModelId → 升级级数 → 原位置，五个文件的抽牌堆候选排序都改用 `card_draw_order_key`；CompareTo 的附魔、苦痛等后续键未实现。转译对拍适配层本来就按游戏顺序排，无需同步

### 子弹时间 BulletTime 与各文件的 set_to_free_this_turn 条件（卡牌）

- **Rust 位置**：`sts2-content/src/cards/silent.rs` 的辅助与 `CardId::BulletTime` 臂；同样条件的副本在 `ironclad.rs`、`defect.rs`、`fool.rs`、`colorless_special.rs`、`relics/batch_a_m.rs`、`relics/batch_n_z.rs`、`potions/mod.rs`
- **Rust 值**：BulletTime 对手里每张牌都调辅助；辅助只在「不是 X 费」时写能量覆盖字段并加 `SetThisTurnOrUntilPlayed(0)`，星费覆盖则除 X 星费外一律写 0
- **原版值**：`BulletTime.OnPlay` 跳过 `EnergyCost.CostsX` 的牌；`CardModel.SetToFreeThisTurn` = `EnergyCost.SetThisTurnOrUntilPlayed(0)` + `SetStarCostThisTurn(0)`，前者只在 `cost != 0 || Canonical >= 0` 时加修正（X 费牌照加，规范费用 -1 的不能打出的牌不加）；后者无条件
- **影响判断**：大概率无影响（不能打出由关键词决定；X 费的费用不看本地修正）
- **来源**：转译审计扩大，2026-11-30（BulletTime 54/120）
- **修复**：5c53d58，8 份副本合并为 `cards::set_to_free_this_turn`，照原版条件（X 费牌只补修正列表、不写内核的能量覆盖字段）；BulletTime 跳过 X 费牌

### 战斗正在结束 / 已结束时生成牌的处理 AdaptiveStrike、Stoke 与 enter_combat（卡牌）

- **Rust 位置**：`sts2-content/src/cards/defect.rs`（`CardId::AdaptiveStrike` 臂）；`sts2-content/src/cards/ironclad.rs`（`CardId::Stoke` 臂）；`sts2-kernel/src/commands/card_pile.rs` 的 `enter_combat_internal`（只查「正在结束」，不查「战斗进行中」）
- **Rust 值**：① AdaptiveStrike 正在结束就整段跳过（不记生成、不发钩子）；② Stoke 消耗手牌途中战斗已经结束时，仍把新牌放进手牌、记生成、发钩子
- **原版值**：`CardPileCmd.AddGeneratedCardsToCombat` 先查 `IsInProgress`，不在进行中就什么也不做；在进行中但正在结束时照样记生成、发 `AfterCardGeneratedForCombat`，只是不放进牌堆
- **影响判断**：大概率无影响
- **来源**：转译审计扩大，2026-11-30（AdaptiveStrike 30/120、Stoke 6/120）
- **修复**：5b80488，内核新增 `card_pile::add_existing_generated_card_to_combat`（不在进行中返回 false；否则 `enter_combat` + 两个生成钩子），两张牌改用它。`is_in_progress` 在出牌中途就变假是否对应原版「已结束」没有核对，另记一条

### AnyAlly 牌的可打出判断把召唤物算作队友 engine.rs（机制）

- **Rust 位置**：`sts2-kernel/src/engine.rs` 约 657–665 行（`TargetType::AnyAlly` 的 `has_ally`）
- **Rust 值**：除玩家外只要有一个活着的友方生物（包括 Osty）就算可打出
- **原版值**：`CardModel.CanPlay` 要求活着的玩家生物 ≥ 2，否则 `NoLivingAllies`
- **影响判断**：大概率无影响（16 张 AnyAlly 牌全是多人专用）
- **来源**：转译审计扩大，2026-11-30
- **修复**：57f219a，改为数活着的玩家生物 ≥ 2

### 对拍未归因：IronClub 计数到了但没抽牌（机制）

- **Rust 位置**：`sts2-kernel/src/engine.rs` 出牌流程（AfterCardPlayed 之后不检查待选项）
- **Rust 值**：IronClub 第 8 张牌抽 1，抽牌堆空、洗牌后 StratagemPower 要选牌；待选项被丢掉，既没问选择也没做剩余抽牌
- **原版值**：抽牌 → 洗牌 → StratagemPower 选 1 张进手 → 继续抽牌（真游戏手牌 +2）
- **影响判断**：会改变战斗结果（手牌不同）
- **来源**：锁步对拍覆盖扩大 `cov-sweep-7002-b f152 s10`（未归因第 1 项）；第四轮定位（实测）
- **修复**：ef2d548，AfterCardPlayed 留下待选项时垫一帧出牌续行（哨兵 `RESUME_AFTER_PLAYED_HOOKS`），选完跳过已做的 AfterCardPlayed 接着收尾；复现包重放与真游戏 0 处差异

### 对拍未归因：MonologuePower `_strengthApplied` 差 1（能力）

- **Rust 位置**：`sts2-content/src/powers/batch_a_m.rs` `PowerId::MonologuePower` 的 AfterCardPlayed
- **Rust 值**：施加力量让力量从 -1 归零被移除后，用旧下标写计数，写到别的能力上
- **原版值**：StrengthApplied 每次 +Strength，回合结束回退
- **影响判断**：会改变战斗结果（回合结束力量回退量不同）
- **来源**：锁步对拍覆盖扩大 `cov-sweep-7002-b f107`（未归因第 2 项）；第四轮定位（实测）
- **修复**：ba212f6，施加后按句柄重新找自己；两个复现包重放与真游戏 0 处差异

### 对拍未归因：ChoChorus 自动打出 WahKi 后 StretchPower 没移除（能力）

- **Rust 位置**：`sts2-content/src/powers/batch_n_z.rs` `PowerId::StretchPower`
- **Rust 值**：按出牌序号匹配；外层合唱收尾时序号被重建成内层哇奇的，匹配失败
- **原版值**：按 CardPlay 引用匹配，减层并移除
- **影响判断**：会改变战斗结果（之后的格挡加成不同）
- **来源**：锁步对拍覆盖扩大 `cov-sweep-7002-a f58 s6`（未归因第 3 项）；第四轮定位（实测）
- **修复**：d9bb1bd，改按牌句柄匹配；根因另记一条（出牌续行的序号）

### 对拍未归因：GamblersBrew 弃多张奇巧牌（药水）

- **Rust 位置**：`sts2-content/src/potions/mod.rs` `gamblers_brew_resume`；`relics/batch_a_m.rs` GamblingChip
- **Rust 值**：先弃牌并立即自动打出奇巧牌，再抽牌
- **原版值**：`CardCmd.DiscardAndDraw`：先弃、再抽，最后才自动打出奇巧牌
- **影响判断**：会改变战斗结果（牌的去向不同）
- **来源**：锁步对拍覆盖扩大 `cov-hr-4026-b f100 s0`、`f190 s2`（未归因第 4 项）；第四轮定位（实测），不是对拍器映射问题
- **修复**：53ebbcd，内核新增 `card::discard_and_draw`，GamblersBrew 与 GamblingChip 改用它；两个复现包重放与真游戏 0 处差异

### 洗牌时多张「完美契合」PerfectFit 置顶的先后次序 card_pile 洗牌（附魔）

- **Rust 位置**：`sts2-kernel/src/commands/card_pile.rs` 洗牌（约 548–562 行）：按**洗好之后**的 `combined` 次序逐张调 `enchantment_modify_shuffle_order`
- **Rust 值**：有两张以上带 PerfectFit 的牌时，洗好后次序靠后的那张最后被插到顶上
- **原版值**：`Hook.ModifyShuffleOrder` 按 `CombatState.IterateHookListeners` 遍历，牌按各牌堆**当前**次序（洗牌时牌还在原牌堆里，弃牌堆按弃牌次序）列出；`PerfectFit.ModifyShuffleOrder` 每次把自己的牌移到列表首位，所以原牌堆里靠后的那张最终在顶上（读码）
- **影响判断**：会改变战斗结果（抽到哪一张不同；两张若关键词、附魔外的状态不同，打出效果也不同）。只在同时有两张以上 PerfectFit 牌参与洗牌时出现
- **来源**：选牌按身份映射后的重跑（`docs/fidelity/lockstep-pick-mapping.md`），`pm-hr-4026-b f147 s11`：弃牌堆里两张 PerfectFit 的 SolarStrike（一张是复制出的、带外加 Ethereal），回合结束洗牌，真游戏抽到带 Ethereal 的那张，Rust 抽到另一张（实测，复现包 `target/lockstep/pm-hr-4026-b/repro/other/player.hand___.localKeywords/f147-s011`）。此前这类互换只表现为未分层的 `localKeywords` 差异，连走不重新对齐；新的出牌身份检查在第 13 步把它报成映射发散
- **修复**：ea2c07f，洗牌时按「抽牌堆当前次序 → 弃牌堆当前次序」逐张问 PerfectFit；复现包 `pm-hr-4026-b f147-s011` 重放后 `localKeywords` 差异消失（实测）

### 痛打 BeatDown 停在选择上后续打的牌的目标次序（卡牌）

- **Rust 位置**：`sts2-content/src/cards/colorless_special.rs` `CardId::BeatDown` 臂
- **Rust 值**：某张被打出的牌停在选择上后，其余已选定的牌交给 AutoPlayResume 续打，AnyEnemy 目标在打出时随机取（CardCmd.AutoPlay 的做法），且在不可打出 / ShouldPlay 检查之后才取
- **原版值**：`BeatDown.OnPlay` 每张都先用 CombatTargets 随机取目标再 `CardCmd.AutoPlay`，即使这张随后被 ShouldPlay 拦下也已消耗一次随机数
- **影响判断**：大概率无影响，只在「停在选择上之后、剩余某张被拦下」时随机数消耗次序不同；没有停在选择上时逐张逻辑与原版相同
- **来源**：第三轮修复循环自动出牌，2026-11-30；见 ddb5a64
- **修复**：e93f447，照灾厄的做法改用续行步：剩余已选定的牌暂存在痛打自己的私有字段，选完回到痛打逐张继续，每张先取目标再检查能否打出（构造实例：被 ShouldPlay 拦下的牌也消耗一次 CombatTargets）；续行帧结构未改

### 钩子在改动能力列表的命令之后继续用旧的 power_idx（能力，同类风险）

- **Rust 位置**：`sts2-content/src/powers/batch_a_m.rs`、`batch_n_z.rs` 各能力臂里，先 `power::apply` / `remove_*`（可能让同一生物的别的能力归零移除、下标前移）再用 `power_idx` 读写自己字段的写法
- **Rust 值**：下标指到别的能力上，字段写错地方
- **原版值**：能力对象引用不受影响
- **影响判断**：不确定。第四轮实测并修了 MonologuePower（ba212f6，力量 -1 → 0 被移除后 `_strengthApplied` 写错）；其余能力没有逐个核对（读码推断）
- **来源**：第四轮定位对拍未归因项 `cov-sweep-7002-b f107`，2026-11-30
- **修复**：第五轮核实不需要再改。对 `powers/batch_a_m.rs`、`batch_n_z.rs`、`powers/mod.rs` 里所有在可能改动能力列表的命令之后出现 `power_idx` 的地方逐个对照（脚本列出 70 处，多数是同一能力的其他钩子臂、辅助函数定义或分发管线）：真正「先改列表、再用旧下标写回」的只有已修的 Monologue；AutomationPower 在 `gain_energy` 之后写字段，`gain_energy` 只调查询钩子、不增删能力；`batch_n_z.rs` 一律按句柄定位；分发入口每个监听者都按句柄重新解析下标；`power::modify_amount` 内部也按句柄重新定位（读码）

### 降级时丢掉战斗中外加的关键词 card::downgrade（机制）

- **Rust 位置**：`sts2-kernel/src/commands/card.rs` `downgrade_unchecked_not_ending`（DampenPower 去掉全部升级时调用）
- **Rust 值**：本地关键词直接回到规范关键词，战斗中外加的虚无 / 固有 / 保留丢失
- **原版值**：`CardModel.DowngradeInternal` 把本地关键词重建为「规范关键词 ∪ 外加 − 外减」
- **影响判断**：会改变战斗结果（虚无、保留、固有决定牌的去留）。对拍 `pm-hr-4026-a f51`（MusicBox 复制品被降级后在消耗堆里丢了虚无）、`f81`（Venerate 丢了外加的固有 + 保留）表现为未分层 `localKeywords` 差异，原记为「带 Hexed 的牌离开手牌后丢了外加关键词」，实际与 Hexed 无关（实测：两局都有 MagiKnight 的 DampenPower）
- **来源**：第五轮定位选牌映射文档 3.2 的未归因项，2026-12-01
- **修复**：1a78f3d，照原版重建；另加 `card::apply_keyword`

### 用 CardCmd.ApplyKeyword 加的关键词不记进「外加」（卡牌 / 能力 / 遗物）

- **Rust 位置**：`sts2-content/src/powers/batch_a_m.rs`（CallOfTheVoidPower、MasterPlannerPower）、`sts2-content/src/relics/batch_a_m.rs`（ChoicesParadox、MusicBox）
- **Rust 值**：只写本地关键词
- **原版值**：`CardCmd.ApplyKeyword` → `CardModel.AddKeyword`：同时加入本地与「外加」、从「外减」去掉
- **影响判断**：会改变战斗结果（与上一条合起来：之后被降级时丢失）；单独看只差在记账层 `keywordsAddedFromOutside`
- **来源**：同上
- **修复**：f542cae，4 处改用 `card::apply_keyword`

### KnowledgeDemon 的诅咒能力没有施加者（怪物）

- **Rust 位置**：`sts2-content/src/monsters/act2.rs` KnowledgeDemon 选牌续行里的 `power::apply(.., applier = None, ..)`
- **Rust 值**：DisintegrationPower / MindRotPower / SlothPower / WasteAwayPower 的施加者为空
- **原版值**：四张诅咒牌的 `OnChosen` 以牌的主人（玩家）为施加者
- **影响判断**：大概率无影响（没找到读这四个能力施加者的结算），但按施加者分发的钩子拿到的参数不同；对拍未分层差异「玩家能力的 applierCreatureHandle」（千场 391 步）全部来自这里
- **来源**：第五轮未分层私有字段分诊，2026-12-01
- **修复**：c4f88de

### Fetch 记录的出牌阵营编码与抓取器不同（卡牌，导入口径）

- **Rust 位置**：`sts2-content/src/cards/necrobinder.rs` `fetch_has_been_played_this_turn` / `fetch_record_play_finished`
- **Rust 值**：阵营按 Player=0、Enemy=1 记
- **原版值**：抓取器按原版 `CombatSide` 枚举（None=0、Player=1、Enemy=2）导出 `Fetch._finishedSide`
- **影响判断**：会改变战斗结果，但只在回合中途导入、且本回合已打出过 Fetch 时：Rust 判成没打过，再打 Fetch 多抽一张（构造实例，实测）
- **来源**：第五轮未分层私有字段分诊（`Fetch._finished*`），2026-12-01
- **修复**：e9828c6，改用原版枚举值；语料里现有的 Fetch 字段都是「未打出」哨兵，不受影响

### ChainsOfBindingPower 本回合已束缚张数在导入时丢失（能力，导入口径）

- **Rust 位置**：`sts2-content/src/powers/batch_a_m.rs` `chains_of_binding_can_afflict_on_draw`（按 `BoundAfflicted` 事件计数）；`sts2-kernel/src/snapshot.rs` 导入
- **Rust 值**：抓取器导出私有字段 `_cardsAfflictedThisTurn`、不导出事件，导入后计数为 0
- **原版值**：每回合只给抽到的牌束缚 Amount 张，按战斗历史计数
- **影响判断**：会改变战斗结果，但只在回合中途导入、且本回合已束缚过时：之后抽到的牌被多束缚（构造实例，实测）。连走对拍里的差异只是表示不同
- **来源**：第五轮未分层私有字段分诊，2026-12-01
- **修复**：a996628，导入时按字段补齐本回合缺的事件

### ArtOfWar 重置能量时不清标志（遗物）

- **Rust 位置**：`sts2-content/src/relics/batch_a_m.rs` `RelicId::ArtOfWar`
- **Rust 值**：只在本方回合结束时更新；重置能量时不清「本回合打过攻击」
- **原版值**：第 2 回合起重置能量时判定完就把「上回合 / 本回合打过攻击」都清掉；「上回合打过攻击」为真时打出的攻击不记
- **影响判断**：会改变战斗结果，但只在敌方回合（本方回合结束到下次重置能量之间）打出攻击时：Rust 把它算进下一回合，再下一回合少 1 能量（构造实例，实测）；其余时候只是回合中字段值不同（对拍 413 步）
- **来源**：第五轮未分层私有字段分诊，2026-12-01
- **修复**：3cc6eb8

### Decimillipede 段死亡后 DEAD_MOVE 记为不可切换（怪物）

- **Rust 位置**：`sts2-content/src/powers/batch_n_z.rs` `PowerId::ReattachPower` 的 AfterDeath
- **Rust 值**：`next_move_can_transition_away = false`（招式滚动处另做了补偿）
- **原版值**：DEAD_MOVE 是普通招式，可切换
- **影响判断**：大概率无影响（其余读取方都要求生命 > 0）
- **来源**：第五轮未分层私有字段分诊（`nextMoveCanTransitionAway`），2026-12-01
- **修复**：b2aa615

### 出牌续行重建的出牌序号是最后开始的那张牌的 engine.rs CardPlayResume（机制）

- **Rust 位置**：`sts2-kernel/src/engine.rs` 里各处从 `ContinuationFrame::CardPlayResume` 重建 `CardPlayContext` 的地方（`play_ordinal: state.player.counters.last_started_play_ordinal()`，约 5 处）
- **Rust 值**：一张牌的效果里先自动打出别的牌、在那张牌的选择上停下，选完回到外层牌收尾时，外层牌 AfterCardPlayed 等钩子拿到的出牌序号是内层（最后开始的）牌的
- **原版值**：钩子拿到的是同一个 CardPlay 对象
- **影响判断**：不确定。第四轮实测的 StretchPower（合唱 + 哇奇，`cov-sweep-7002-a f58 s6`）已改为按牌句柄匹配（d9bb1bd）；其余按序号匹配的读取方（SongPath / Tune / ViolentChord 的「本回合首张」、Unmovable）在这个窗口里可能匹配错（读码推断，未构造实例）。根治要给 `CardPlayResume` 加出牌序号字段，搜索的打包器（`sts2-search/src/packer.rs`）逐字段编码这个帧，不在第四轮范围
- **来源**：第四轮定位对拍未归因项，2026-11-30；见 `docs/fidelity/fork-fixes-round4.md`
- **修复**：9d4d377（续行帧 CardPlayResume 带 play_ordinal；搜索打包器编码新字段、停在选择上时规范哈希混入整段续行帧）。StretchPower 按牌句柄匹配保留（第六轮，`docs/fidelity/fork-fixes-round6.md`）

### AfterCardPlayed 钩子里的选择在同一时机的其余监听者之后才问 engine.rs RESUME_AFTER_PLAYED_HOOKS（机制，近似）

- **Rust 位置**：`sts2-kernel/src/engine.rs` `pause_after_played_hooks`（ef2d548）；`hooks::after_card_played` 的 `dispatch_void_combat_slot` 不在监听者之间检查待选项
- **Rust 值**：某个 AfterCardPlayed 监听者（如 IronClub 抽牌 → 洗牌 → StratagemPower）留下待选项后，其余 AfterCardPlayed / AfterCardPlayedLate 监听者先跑完，再问选择、做剩余抽牌
- **原版值**：钩子里的选择当场等待，后面的监听者在选择处理完之后才执行
- **影响判断**：大概率无影响，只在同一次出牌有多个 AfterCardPlayed 监听者、且它们之间有先后依赖时不同。别的「不支持暂停」的钩子时机（回合结束、伤害后等）里留下的待选项是否同样被丢掉，没有逐个核对（读码推断）
- **来源**：第四轮修 IronClub（对拍 `cov-sweep-7002-b f152 s10`），2026-11-30
- **修复**：915c669（逐个监听者跑，留下待选项就停；新续行帧 AfterCardPlayedResume 记剩余监听者）。其它时机见未修复「钩子与牌效果里的抽牌洗牌选择不当场等待」（第六轮，`docs/fidelity/fork-fixes-round6.md`）

### 内核在出牌中途就把 is_in_progress 置假（机制）

- **Rust 位置**：`sts2-kernel/src/engine.rs` `check_win_condition`；出牌收尾里 `card_or_potion_effect_depth > 0` 或处在回合开始 / 结束的自动出牌阶段时也调用它（约 1323–1331 行），所以嵌套自动打出的牌一收尾就可能把 `is_in_progress` 置假
- **Rust 值**：最后一个敌人死后、外层牌（或回合开始的自动出牌阶段）的效果还没做完时，`is_in_progress` 已为假，之后生成牌按「战斗不在进行中」处理（5b80488 起什么也不做），依赖 `is_in_progress` 的遗物（如 MusicBox）也不再触发
- **原版值**（第五轮读码核实）：`IsInProgress` 只在 `CheckWinCondition` 里变假，而它只在「安全点」调用：每个 GameAction（整次出牌、用药）执行完之后、每个敌人行动之后、回合开始的自动出牌阶段整体做完之后等；`CardCmd.AutoPlay` 嵌套打出的牌收尾时不调用。所以外层效果做完之前一直是「进行中但正在结束」（`IsEnding` 为真），生成牌照样记一笔生成、发生成钩子，只是不放进牌堆
- **影响判断**：大概率无影响，差在 `cardsGeneratedThisCombat` 计数、生成钩子与少数看「进行中」的遗物（战斗已在结束）。改法是去掉嵌套收尾处的胜负判定、只在动作边界判定，但牵涉出牌、用药、敌方回合等多条续行路径的提前返回，第五轮没有改
- **来源**：第四轮修转译审计第 3 条（Stoke），2026-11-30；第五轮核实原版时机，2026-12-01
- **修复**：3eb799c（嵌套收尾不判胜负，交给外层动作边界）（第六轮，`docs/fidelity/fork-fixes-round6.md`）
- **第七轮补充**：终局比较里的 Jackpot 一例（致死后原版仍掷 3 次生成、记 3 次生成）在第六轮代码上仍不一致，原因不在 `is_in_progress`，而是 Jackpot 自己用「正在结束」整段跳过了生成：e898f12 去掉（测试 `cards_regent_necro::jackpot_kill_still_generates_three_cards_while_ending`）。同类排查 32 处牌效果里的结束判断，另有 PunchOfJoy、Growth（少推进一次 CombatCardSelection）、TheSun（少记两次生成）不一致，8e8be16 修（测试 `cards_fool::punch_of_joy_kill_still_shuffles_sadness_with_card_selection_rng`）；其余都与原版命令自身的判断等价。注：原版生成钩子在正在结束时被监听者迭代过滤，两边都空转，可观察的只有随机数与生成计数（第七轮，`docs/fidelity/fork-fixes-round7.md`）

### Decimillipede 段死亡时切到 DEAD_MOVE 不检查当前招式能否切换（怪物）

- **Rust 位置**：`sts2-content/src/powers/batch_n_z.rs` `PowerId::ReattachPower` 的 AfterDeath 臂（`set_monster_move_immediate` 不看当前下一招的可切换标志）
- **Rust 值**：段死亡时无条件把下一招改成 DEAD_MOVE
- **原版值**：`MonsterModel.SetMoveImmediate` 只在当前下一招 `CanTransitionAway` 为真（或强制）时才换；段被眩晕（眩晕招式要求先执行一次）后再被打死时保留眩晕招式（读码）
- **影响判断**：大概率无影响：只在同一回合先眩晕、再打死某一段时出现，之后原版那一段的行动顺序（眩晕 → 跟进招式）与 Rust（DEAD → REATTACH）不同；没有构造实例
- **来源**：第五轮分诊 `nextMoveCanTransitionAway` 未分层差异时读码，2026-12-01
- **修复**：29a9860、03650ae（测试夹具）（第六轮，`docs/fidelity/fork-fixes-round6.md`）

### 实际费用先把本地修正截到 0、再加全局修正 ordering.rs resolve_local_energy_cost_card（机制）

- **Rust 位置**：`sts2-kernel/src/ordering.rs` `resolve_local_energy_cost_card` 末尾 `cost.max(0)`，之后 `resolve_energy_cost` 才调 `hooks::modify_energy_cost_in_combat` 并再截一次
- **Rust 值**：本地修正把费用压到 0 以下时先截成 0，再加全局修正。例：基础 3 费、4 条 `AddThisCombat −1`、有 `BorrowedTimePower`（+1）→ max(0, −1) + 1 = **1**
- **原版值**：`CardEnergyCost.GetWithModifiers` 依次套本地修正（中间值可为负）、再套 `Hook.ModifyEnergyCostInCombat`，最后才 `Math.Max(0, …)` → max(0, −1 + 1) = **0**（读码）
- **影响判断**：会改变战斗结果（这张牌在这一回合能不能打、打完剩多少能量）。方向是 Rust 把牌算贵，对玩家不利，搜索不会因此高估自己。只在「本地修正压到 0 以下 + 有加费的全局修正（如借来的时间 BorrowedTime 的 BorrowedTimePower）」时出现
- **来源**：把 Rust 路线放回真游戏回放（`docs/fidelity/replay-in-game.md` 第 2.1 节），`q015-o069-necrobinder-soul-nexus-elite` 生产配置路线第 33 步打出升级的借来的时间后，抽牌堆里「忧郁」Melancholy（死过 4 个生物，4 条 −1）Rust 实际费用 1、真游戏 0（实测，复现包 `target/replay/all/routes/q015-o069-necrobinder-soul-nexus-elite--prod-r0/first-div-s033/`）；参照表路线第 44、45 步同样。两条路线都没在那一回合打这张牌，结局一致

---
- **修复**：23a2d37。补充：原版全局修正钩子对原费用 < 0 原样返回（不交给监听者），所以本地压到负数时加费修正根本不生效、结果为 0，上面「−1 + 1 = 0」的算式结果对、理由不准；搜索推演里的费用快路径没改，见未修复「推演快路径的实际费用仍先截本地再加全局」（第六轮，`docs/fidelity/fork-fixes-round6.md`）

### 开局停在待选项上的状态不能导出（`BattleState.pending`）

- **现状**：`LiveStateJson` 没有待选项与续行帧，导入写死为空；导出这样的状态等于另一场战斗（`docs/fidelity/snapshot-fidelity.md` 现象 2）。上游只在出牌阶段、没有待选项时抓状态，所以按约定不做可导出的待选项
- **防呆**：e834eb4，`sts2 new` 遇到开局待选项直接报错（写明来源与候选数，提示用场景文件求解）；`step-host` 停在选择上时在标准错误提示不要把响应里的 state 单独喂回。内核 `export_live_state` 与 `sts2 step` 的既有协议未改
- **涉及**：社区语料 q001-q07（烤手套）、q003-o006（赌博筹码）只能以场景文件形式求解
- **来源**：第二轮修复 C 组，2026-11-30
- **修复**：d5e039c（LiveStateJson 可选字段 pendingContinuation：待选项、续行帧与动作中途的引擎字段；sts2 new 不再拒绝）（第六轮，`docs/fidelity/fork-fixes-round6.md`）

### 幽灵种子开战时加的虚无没记进「外加」关键词 GhostSeed（遗物）

- **Rust 位置**：`sts2-content/src/relics/batch_a_m.rs` `RelicId::GhostSeed` 的 `AfterRoomEntered` 分支
- **Rust 值**：只把虚无写进本地关键词，`keywords_added_from_outside` 为空
- **原版值**：`CardCmd.ApplyKeyword` → `CardModel.AddKeyword`，同时记进外加集合（降级重建本地关键词时靠它保留虚无）
- **影响判断**：大概率无影响（锁步从真游戏抓的状态出发，外加集合由抓取给出；只有 Rust 自己开战、之后战斗中又降级这张牌才会丢虚无）
- **来源**：遗物触发覆盖的开战差分对拍（`rc-sc3`，`keywordsAddedFromOutside` 真游戏 8 张、Rust 0 张），2026-12-01；见 `docs/fidelity/relic-coverage.md`
- **修复**：5764289，改用 `card::apply_keyword`；测试 `relics_a_m::ghost_seed_room_entered_records_ethereal_as_added_keyword`


### 同一根换一个进程求解，展开节点数差几个（搜索）

- **Rust 位置**：`sts2-search/src/packer.rs` `hash_pending_contents` → `write_pending` → `write_choice_request` 的 `w.cow_str(&req.source_id)`
- **Rust 值**：停在选择上的局面，规范哈希里混进了待选项来源编号字符串的**地址**（打包编码对 `&'static str` 只写地址与长度）；地址随进程的地址空间随机化变化，哈希进了束截断的平局决胜与置换表分桶，于是同一根、同一二进制、`--dop 1`、不限时，跨进程节点数差几个（实测一根 5 个进程 87561 / 87562，转移数各不相同）；同一进程内逐字相同
- **原版值**：不是原版行为问题
- **影响判断**：大概率无影响（实测的那一根路线与分数相同；抽 30 根各 3 个进程 0 根有差异），但会让跨进程的 `--exact` 回归、宿主子进程版与进程内版的对照出现与改动无关的差异
- **来源**：整局宿主进程内对照，2026-12-01；见 `docs/host/inprocess.md` 第 4 节、`docs/search/dop-determinism.md` 第 7 节
- **修复**：`search/xproc-determinism` 分支 af1dfef。哈希用的编码改写字符串内容，节点存储的打包编码不变；测试 `sts2-cli/tests/cross_process_determinism.rs`（同一根起 3 个进程逐字相同）。社区 64 根同进程结果修复前后逐根相同

### 降级后不重放附魔的 OnEnchant，余烬的牌变回规范费用 card::downgrade（机制）

- **Rust 位置**：`sts2-kernel/src/commands/card.rs` `downgrade_unchecked_not_ending`（DampenPower 去掉全部升级时调用）
- **Rust 值**：基础费用重置为规范费用后不再处理附魔，带余烬（TezcatarasEmber）的牌降级、还原升级后从 0 费变成 1 费
- **原版值**：`CardModel.DowngradeInternal` 末尾 `Enchantment?.ModifyCard()` → `OnEnchant()`，余烬再把基础费用归零
- **影响判断**：会改变战斗结果（费用）。整局验收 NECROBINDER-ACCEPT-10 第 21 场（KNIGHTS_ELITE）回放选牌映射失败
- **来源**：整局正式验收（accept-a10），2026-12-01；见 `docs/fidelity/fork-fixes-round9.md` 第 1 节
- **修复**：9642dfc；测试 `powers_a_m::dampen_downgrade_reapplies_tezcataras_ember_cost`

### Simpleton / Stampede 在战斗正在结束时不再挑牌 run_auto_post_play_power（能力）

- **Rust 位置**：`sts2-content/src/powers/batch_n_z.rs` `run_auto_post_play_power`；`sts2-kernel/src/hooks.rs` `continue_after_auto_post_play_phase_entered`
- **Rust 值**：正在结束时跳出循环、监听者之间提前返回，少消耗 CombatCardSelection
- **原版值**：循环与 `Hook.AfterAutoPostPlayPhaseEntered` 都不判正在结束，照常 `CombatCardSelection.NextItem`，只是 `CardCmd.AutoPlay` 直接返回
- **影响判断**：大概率无影响（战斗已结束），只影响终局随机数流计数（整局验收 FOOL-ACCEPT-09 第 8 场 `rngRun` 差 1）
- **来源**：整局正式验收（accept-a10），2026-12-01；见 `docs/fidelity/fork-fixes-round9.md` 第 2 节
- **修复**：003f31a；测试 `powers_n_z::simpleton_keeps_consuming_selection_rng_after_combat_ends`

### 终局摘要比较把事件给的特殊卡牌奖励当成小偷还回的牌（工具口径）

- **Rust 位置**：不是内核规则；`tools/lockstep-host/RouteReplay.cs` `LiveTerminalExtra`（整局外壳链接同一文件）
- **Rust 值**：真游戏一侧把房间 `ExtraRewards` 里所有 `SpecialCardReward` 都算进 `thiefReturnedCards`
- **原版值**：事件 TheLanternKey 开战前就把 LANTERN_KEY 作为特殊卡牌奖励放进房间；小偷还牌的奖励另设描述来源 ThievingHopperWeak
- **影响判断**：无（战斗过程一致），整局验收 MYSTERIOUS_KNIGHT 事件战 3 场误报
- **来源**：整局正式验收（accept-a10），2026-12-01；见 `docs/fidelity/fork-fixes-round9.md` 第 4 节
- **修复**：a71c0a6，只收描述来源是 ThievingHopperWeak 的；只编译验证，没重跑

### 外壳压选牌器后回合开始的选择不暂停，与 AfterSideTurnStart 的次序与正式游戏相反（外壳）

- **Rust 位置**：不是内核规则；整局外壳 / 对拍器回放用 `CardSelectorStack.PushSelector` 压 `RouteCardSelector`（`tools/lockstep-host/RouteReplay.cs`、`tools/laplace-host/ShellCombat.cs`）
- **Rust 值**：内核按正式游戏（界面选择）的次序：`AfterPlayerTurnStart` 的选择暂停 → 先跑 `AfterSideTurnStart` / 球的回合开始 → 再完成选择
- **原版值**：选牌器栈上有选牌器时 `CardSelectCmd.FromHand` 不发 `SignalPlayerChoiceBegun`、同步选完，选择的结果在 `AfterSideTurnStart` 之前就生效；正式游戏没有选牌器，与内核同序
- **影响判断**：会改变回放结果（只在外壳里）：回合开始有手牌选择、同回合 `AfterSideTurnStart` 效果看得见或改变选择结果的场次。第八轮 ENTROPY_POWER + CROSSBOW（生成流位置互换）、第九轮 TYRANNY_POWER + FURNACE_POWER（君王之剑先被消耗再锻造，新建了一把，真游戏提前 3 步结束）
- **来源**：第八轮甲 4、第九轮甲 3（整局验收 REGENT-ACCEPT-15 第 19 场），2026-12-01；见 `docs/fidelity/fork-fixes-round9.md` 第 3 节
- **修复**：未修；外壳侧建议改走 `LocalSelector` 的暂停路径，或把这类场次单列为外壳已知差异（见第九轮文档第 3 节）

### 钩子途中留下的待选项要等这一段跑完才停 pause_end_turn_at / pause_before_enemy（内核续行）

- **Rust 位置**：`sts2-kernel/src/engine.rs` `continue_end_player_turn_from`（按 `END_TURN_STAGE_*` 分段停）、`execute_enemy_turn_from`（每只敌人行动前停）、`end_enemy_turn` / `start_turn`（不停）
- **Rust 值**：某个钩子在一段的中途留下待选项（如回合结束第 1 个球的被动打死敌人 → 小恶魔之角抽牌 → 洗牌 → 计谋），这一段剩下的部分（其余球的被动、怪物多段攻击的后几下）先跑完，再停下问选择；敌方回合结束钩子与玩家回合开始前段留下的待选项不单独停，推迟到回合开始抽牌之后由 `finish_player_turn_start` 接住，若 BeforeHandDraw 也要停则会覆盖前者
- **原版值**：钩子用 PlayerChoiceContext 当场等选择，做完才接着跑同一段的其余部分
- **影响判断**：大概率无影响：只在同一段剩余部分与选择结果互相影响时才有差别（例如选进手的牌被后续效果看见）；后两种时机没有遇到实例
- **来源**：修 `unsupported_outer_unwind_frame`（整局小试点 PLT1000005 第 16 场）时读码，2026-12-02；见 `docs/fidelity/outer-unwind-frame.md` 第 6 节
- **修复**：未修；回合结束 6 段与敌方回合逐只敌人的停顿点已修（同一文档第 3 节）

### 掠夺 Pillage 与「没打出去」的自动出牌连锁被截断（内核，有意与原版不同）

- **Rust 位置**：`sts2-kernel/src/commands/autoplay.rs` `count_unplayed_autoplay`（`play_cards_core` / `from_prepaid_card` 里不打出直接进结果牌堆的四个出口）；`sts2-content/src/cards/ironclad.rs` `PILLAGE_MAX_DRAWS`
- **Rust 值**：单个动作内自动出牌（含因不能打出 / ShouldPlay 拒绝 / 没有目标而没打出去的）超过 1000 次报 InvalidAction；Pillage 一次打出抽牌超过 1 万次报 InvalidState；搜索丢弃该分支
- **原版值**：没有上限；Pillage + HellraiserPower + ChainsOfBindingPower（女王首领）这条连锁在原版里不会终止（真游戏卡死）
- **影响判断**：大概率无影响：只截断原版里本来就不会结束的连锁，正常连锁远低于上限；修前内核在这里死循环、内存无限增长，整局外壳被系统按低交换空间杀掉
- **来源**：验收批次 ACC-IRONCLAD-14 第三幕首领战外壳静默退出，2026-12-02；见 `docs/host/shell-silent-exit.md`

### 局外 PPO 训练中单局外壳空转并涨内存卡住整轮（外壳，原因未查，已加兜底）

- **Rust 位置**：未定位（外壳或内核循环待查）
- **Rust 值**：恐惧模式 PPO 试点第 22 轮（2,000 局采样）出现 1 局外壳持续空转并增长内存，耗时约 48 分钟后被看门狗强行结束，该局记为崩溃
- **原版值**：非原版规则对比项
- **影响判断**：不确定（发生频率极低，约数万局偶发 1 次；但单局卡死会拖慢整轮采样墙钟）
- **来源**：恐惧模式 PPO 试点第 22 轮实测日志，2026-12-04；原因未查
- **兜底**：外壳客户端加单次请求墙钟上限 `call_timeout_s`（PPO 试点缺省 1800 秒），超时杀掉外壳、该局记崩溃、换新外壳（提交 7374161、39db964）；败局接续一段 0 步时直接中止，不再空转到 60 段（5ef8248）。空转本身的原因仍未查。另：常驻句柄跨求解复用资源时偷牌怪记账列表无限增长（下一条）会让外壳内存涨到数 GB、求解慢约 20 倍，可能就是这里的「空转涨内存」，未用该局复现确认

### 打过偷牌怪之后外壳里每场求解慢约 20 倍、内存涨到数 GB（搜索，已修）

- **Rust 位置**：`sts2-search/src/coordinator.rs` `clone_semantic_history_into`
- **Rust 值**：草稿状态复用时漏拷 `gold_recoverable_on_victory` 与 `thief_returned_deck_cards`，复用的状态一直留着旧列表，偷牌怪（SwipePower）每在推演里死一次就追加一张；常驻句柄复用 PassResources，列表跨求解继续增长，`pack_state` / `unpack_state` 越来越慢。PPO 试点 DRV-DEFECT-147（r029）第二幕打过 THIEVING_HOPPER 之后普通战每场约 20 秒、精英 ENTOMANCER 单次求解 280 秒，整局本机约 370~400 秒（云上 1229 秒），外壳内存 2~3.6 GB
- **原版值**：非原版规则对比项（两个字段只做终局摘要记账，不进哈希与结算）
- **影响判断**：修后无影响：同一局整局 37 秒、结局不变（死于第 48 层 TEST_SUBJECT_BOSS，228 步），ENTOMANCER 11 秒、hpLost 与修前一致；修前终局状态里的这两个记账字段可能带着旧值（终局摘要的偷回牌 / 金币可能不准，未核实）
- **来源**：外壳转储的根按外壳顺序在同一常驻句柄上连解复现，`sts2 solve` 单独求解不慢，2026-12-04
- **修复**：提交 9f54fe2，回归测试 `sts2-search/src/packer.rs` `clone_into_overwrites_terminal_ledger`

### 恐惧模式战斗中出现 `missing power handle` 错误中止（内核，已修）

- **Rust 位置**：`sts2-content/src/powers/mod.rs` `resume_hook_choice`
- **Rust 值**：敌人回合里荆棘打死敌人 → 小恶魔之角抽牌洗牌 → 计谋暂停选牌；内核先做完这只敌人的招式再交出选择，同一招式后面几下把玩家打死，死亡清掉玩家全部能力，搜索再续这次选择时找不到计谋能力，报 InvalidState，整场求解中止（第 0~30 轮 13 局，全部在玩家身上）
- **原版值**：钩子当场等选择；玩家死后战斗结束，不再有这次选择
- **影响判断**：修后无影响：能力主人已死时按空操作返回，战斗照常判负
- **来源**：PPO 试点 DRV-DEFECT-199（r021）本机外壳复现，根交给 `sts2 solve` 复现，2026-12-04
- **修复**：提交 7102870，回归测试 `sts2-content/tests/relics_a_m.rs` `stratagem_choice_resumed_after_player_death_is_noop`

### 外壳战斗回放或动作执行报 `PlayCardAction` / `UsePotionAction` 的 `InvalidOperationException`（外壳，已修）

- **Rust 位置**：未定位（外壳执行回放动作或内核路线合法性待查）
- **Rust 值**：恐惧模式 PPO 试点每轮 2,000 局中有 0~5 局因 `PlayCardAction` / `UsePotionAction` 抛 `InvalidOperationException` 中止，并按败局计
- **原版值**：合法动作序列执行不应抛出 `InvalidOperationException`
- **影响判断**：不确定（频率低，对每轮 2,000 局统计影响小，但需在产品化前排查）
- **来源**：恐惧模式 PPO 试点第 18~28 轮采样统计，2026-12-04
- **原因**：选牌暂停模式下路线选择与真游戏对不上（如内核手里有、真游戏手里没有的牌）时，`RouteCardSelector` 把异常抛进暂停中的动作，动作带着 GatheringPlayerChoice 状态结束（日志 [ERROR]）；钩子动作（如 ToolsOfTheTrade / Tyranny 的回合开始选择）则停在等选择，外壳报 stuck 且盖住了真正的中止原因。DRV-DEFECT-185（r028，SCAVENGE 的选牌对不上）本机复现确认
- **修复**：整局外壳改用 SoftFail：记错误、给合法兜底选择让动作走完，之后按 `pick_map_fail` 发散重新抓根重解；战后 stuck 时中止原因写闭环那条（提交 9b3add6）。修后 DRV-DEFECT-185 不再中止，通关

### 固定种子 `tau = 0` 评测存在约 0.5% 的逐局不确定性（外壳 / 评测，原因未查）

- **Rust 位置**：未定位（跨进程 / 混跑环境下的非确定性来源待查）
- **Rust 值**：同一份策略（`r012`）、同一批 200 颗 `DRV` 种子、`tau = 0` 分别单独静态分片评测与混入训练动态领任务评测，199/200 局胜负、到达层与策略步数完全相同，1 局（`DRV-DEFECT-026`）不同（一次 70 步通关，一次 47 步死于第 33 层，两次均未记录到战斗对不上）
- **原版值**：相同种子与确定性策略下两遍运行应完全一致
- **影响判断**：大概率无影响于宏观趋势比较（约 0.5%），但会影响单种子精确复现与小样本配对归因
- **来源**：恐惧模式 PPO 试点 `r012-final` 与第 12 轮评测对账，2026-12-03
- **后续**（2026-12-04，读码推断，未复现）：第 12 轮那一局（47 步、第 33 层）实为外壳中止，原因是游戏 `ActionQueueSynchronizer.HookActionStarted` 落在线程池上与主线程并发改 List 的竞态（ArgumentOutOfRangeException，非确定）；外壳已把该回调投递回主线程（提交 db92060）。其余不确定性来源未查
