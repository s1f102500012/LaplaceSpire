# 回合结束 / 敌方回合途中留下的待选项：`unsupported_outer_unwind_frame`（2026-12-02）

分支 `fix/kernel-outer-unwind`（起点主线 `d655560`）。来源：整局采数据小试点（pilot-12）种子 `PLT1000005` 第 16 场（DEFECT，TURRET_OPERATOR_WEAK）的开战根交给 `sts2 solve` 必报 `unsupported ContinuationFrame: unsupported_outer_unwind_frame`，fast-normal 与 prod 两档都失败。原版依据是 v0.114.0 反编译（只读），文中只给类名 / 方法名。

标注约定：「实测」是本轮运行的输出；「读码」是读两边源码确认的；「推断」是没有验证的判断。本轮没有运行任何宿主或对拍器。

## 结论

| 项 | 结果 |
|---|---|
| 触发 | 回合结束时闪电球被动打死一个敌人 → 小恶魔之角 GremlinHorn `AfterDeath` 抽 1 → 抽牌堆空、洗牌 → 计谋 StratagemPower `AfterShuffle` 要从抽牌堆选 1 张 |
| 根因 | 内核结束玩家回合（`continue_end_player_turn`）途中不看钩子留下的待选项，照样弃手牌、换到敌方回合、让敌人行动；`execute_enemy_turn_from` 在某只敌人招式后才发现待选项，把它垫在 `EnemyTurnResume` 上返回。选完后展开外层帧时 `unwind_outer_frames` 不认 `EnemyTurnResume`，报错。即使不报错，选择也被挪到了敌人行动之后、弃手牌之后，与原版次序不符 |
| 修法 | 结束回合分 6 段（`END_TURN_STAGE_*`），每段后有待选项就垫 `EndTurnResume { stage }` 停下；敌方回合每只敌人行动前、全部行动后检查待选项，垫 `EnemyTurnResume`；`unwind_outer_frames` 支持 `EnemyTurnResume`、`EndTurnResume` 按 `stage` 续行 |
| 诊断 | `unsupported_outer_unwind_frame` 报错现在带上帧本身与剩余外层帧（`frame=…; remaining_outer=…`） |
| 测试 | `sts2-content/tests/relics_a_m.rs` 新增 2 条，修复前都失败（实测） |

## 1. 定位（实测）

- 只给报错加帧内容后，`sts2 solve root.json --beam 4 --nodes 79` 报 `frame=EnemyTurnResume { current_enemy: CreatureHandle(3), remaining_enemies: [] }; remaining_outer=[]`。
- 临时在搜索的致命错误处导出出错前的暂停状态与父节点动作序列（未提交）：出错的是搜索在第 3 回合结束回合（`EndTurn`）后对计谋选择的枚举（`resolve_choices_recursive`，选第 11 张）。暂停状态的续行帧是 `[EnemyTurnResume{3, []}, AfterShuffleResume{监听者=StratagemPower, remaining_draws=1}]`，此时已经是敌方回合、手牌已弃，TURRET_OPERATOR 已出完招。
- 从根开始的完整复现（20 个动作，`step-host` 可直接重放）：第 1 回合 SWIFT_POTION、31（选 [1]）、32、WEAK_POTION→3、结束回合；第 2 回合 36、38、35、41→2、40→2、39、42、44、41→2、43、37→2、34、45、结束回合；第 3 回合直接结束回合并在计谋选择里选下标 11。第 3 回合开始时 LIVING_SHIELD 剩 1 血、抽牌堆空、弃牌堆 18 张。
- 临时在洗牌停下处打调用栈：`continue_end_player_turn → do_turn_end → orb::passive → apply_lightning_damage → 伤害 → resolve_confirmed_death → GremlinHorn → draw → shuffle`。即 LIVING_SHIELD 是在玩家回合结束时被闪电球打死的，不是被荆棘反伤。
- 前一位子代理沿最终路线逐个前缀穷举没有触发，是因为最终路线第 3 回合不是空过；触发要求「回合结束时闪电球恰好命中 1 血的 LIVING_SHIELD 且抽牌堆为空」（推断）。

## 2. 原版行为（读码）

- `CombatManager.EndPlayerTurnPhaseOneInternal`：`AfterAutoPostPlayPhaseEntered` → `BeforeSideTurnEnd` → `DoTurnEnd`（用 `HookPlayerChoiceContext`，`WaitForCompletion` 等完）→ `BeforeFlush`。
- `DoTurnEnd`：先 `OrbQueue.BeforeTurnEnd(choiceContext)`（球的被动），再按此刻的手牌消耗虚无牌、结算回合结束效果的牌。
- `EndPlayerTurnPhaseTwoInternal`：`FlushPlayerHand`（同样等完选择）→ `AfterSideTurnEnd` → 额外回合判定 / 换边。
- `GremlinHorn.AfterDeath` 加能量、抽 1；`StratagemPower.AfterShuffle` 用传进来的 choiceContext `CardSelectCmd.FromCombatPile` 当场选牌进手。
- 所以原版在弃手牌之前就做完计谋选择，选进手的牌赶上本回合的弃手牌。修复后内核相同：选择停在 `EndTurnResume { stage: 2 }`（球被动之后），选完消耗虚无 / 回合结束牌、BeforeFlush、弃手牌（实测：复现路线选完后第 4 回合正常开始；单测断言选进手的牌进了弃牌堆）。

## 3. 改动

`sts2-kernel/src/engine.rs`：

- `continue_end_player_turn_from(stage)`，阶段：0 BeforeSideTurnEnd（三档）、1 球的 BeforeTurnEnd、2 虚无 / 回合结束牌（原 `do_turn_end` 其余部分，拆成 `do_turn_end_hand_cards`）、3 BeforeFlush、4 弃手牌 + AfterFlush + 回合末清理 + AfterSideTurnEnd、5 额外回合 / 换边。每段后 `pause_end_turn_at` 有待选项就在最外层插 `EndTurnResume { stage: 下一段 }` 返回 `NeedsChoice`。stage 0 与原来「AutoPostPlay 钩子停下后从头结束回合」同义，旧快照兼容。
- `execute_enemy_turn_from`：每只敌人行动前、全部行动完（进 `end_enemy_turn` 前）`pause_before_enemy` 检查待选项，垫 `EnemyTurnResume { current_enemy, remaining_enemies: 从这只起 }`。覆盖敌方回合开始钩子（如毒杀敌人触发小恶魔之角）和上一只死亡清理留下的待选项。
- `unwind_outer_frames` 新增 `EnemyTurnResume` 分支，与 `resume_choice` 同名分支后半段共用 `finish_enemy_move_and_continue`（收尾 `current_enemy`、清延迟死亡、接着让其余敌人行动）。这同时覆盖「怪物招式里留下待选项」：荆棘反伤打死正在攻击的敌人 → 小恶魔之角 → 洗牌 → 计谋，修复前同样报错（单测实测）。
- 帧结构没有变（`EndTurnResume.stage` 本来就是 `u8`，搜索的打包器原样编码），`sts2-search` / `sts2-ffi` 不用改。

## 4. 同类排查：`unwind_outer_frames` 支持列表之外的帧（读码）

| 帧 | 结论 | 理由 |
|---|---|---|
| `EnemyTurnResume` | 本轮已支持 | 见上 |
| `AfterShuffleResume` | 不可能出现在外层 | 只在 `card_pile::shuffle` 里作为待选项的唯一一帧创建，总在栈顶；续行时被弹出消耗，之后的内层停顿把它下面的帧前插，不会把它压到别的帧下面。没有任何地方 `insert(0, AfterShuffleResume)` |
| `PotionUseResume`（`resume_step != u8::MAX`） | 不可能出现在外层 | 只在 `use_potion` / `resume_potion_use` 里作为唯一一帧创建（药水自己要选择时）；药水效果里内层停顿时垫在外层的是 `resume_step = u8::MAX`，已支持 |
| `CardSelectResume`、`DeathRevivalResume` | 不可能出现 | 内核与内容层没有任何地方构造这两种帧（只有定义与搜索打包器的编解码） |

其余帧（出牌、自动出牌、AfterCardPlayed、AutoPrePlay / AutoPostPlay、回合开始两种、EndTurnResume、药水收尾）原来就支持。

## 5. 修复前后对比（实测）

- 原复现根：修复前 fast-normal / prod 都报错；修复后 fast-normal 胜（8 410 节点）、prod 胜（31 520 节点），终局生命 60，回放核对一致。
- `laplace-smoke` 根抽 24 个（小恶魔之角 5、低语耳环 4、百年积木 3、荆棘 2、其他 10），fast-normal 与 prod 两档修复前后逐根比对动作序列散列、节点数、胜负、终局生命、分数：**48/48 完全相同**。
- 定向测试：`cargo test --release -p sts2-kernel -p sts2-content -p sts2-search -p sts2-ffi` 全部通过（见提交说明）。

## 6. 仍是近似 / 没覆盖的（见 `docs/known-issues.md`）

- 待选项在某一段「中途」出现时，内核把这一段剩下的部分先跑完再停（例：第 1 个球的被动触发选择，其余球的被动照样先结算；怪物多段攻击第一下触发选择，后面几下照样打完）。原版当场等选择、做完再接着跑。只在这一段剩余部分与选择结果互相影响时有差别。
- 敌方回合结束钩子（`end_enemy_turn` 里的 BeforeSideTurnEnd / AfterSideTurnEnd）与玩家回合开始前段（BeforeSideTurnStart、清格挡钩子）留下的待选项没有单独停顿，由回合开始抽牌后的 `finish_player_turn_start` 接住（选择推迟到抽牌之后）；若 BeforeHandDraw 本身也要停，后者会覆盖前者。没有遇到实例。
- 修复只在 24 个根上比对，覆盖不到「原来待选项被推迟但没报错」的路径（例如回合结束途中出现选择、但敌方回合没有敌人行动），这些路径修复后行为会变（变得与原版一致），整份语料与对拍回归留给合并后统一跑。
