# 事件逐项走查（2026-12-01）

分支 `checks/event-sweep`（从 `main` e33c382 拉出）。用离线整局外壳的调试入口把游戏里全部事件的每个选项各走一遍，找会抛错、卡住、或把坏状态留给后面的选项。**只找问题、不改外壳**；外壳要改的地方写在各问题的「建议修法」里。

标注：「实测」是本轮运行的输出；「读码」是读外壳源码或反编译源码确认的；「推断」是没有验证的判断。全部是离线宿主里的结果，**没有任何实机或联机验证**。同机另有别的外壳任务在跑，耗时只当量级。

## 0. 结论

- **62 个事件、133 个首层选项、145 条路径**（含 12 条第二页分支），另 3 个前置条件场景（5 条路径）与 2 个 `peek` 场景。整次运行 129 s、69 个外壳进程。
- 走查路径结果（实测）：**正常 143、即时抛错 2、延迟抛错 0、卡住 0、事件战对不上 0、之后行为异常 0、未覆盖 0**（有前置条件的 5 个事件用调试命令满足后全部可选）。场景另得延迟抛错 1、之后行为异常 1（并跨 `reset` 泄漏）。
- 三个已知问题都复现了，各有最小步骤（第 3 节）：
  1. **DENSE_VEGETATION 选 REST**：`DenseVegetation.Rest()` 里 `NDebugAudioManager.Instance` 为空，抛 `NullReferenceException`。牌组 / 遗物里**没有**休息钩子时在选的那一步就中止；有会弹决策点的休息钩子（原始复现里的 `TINY_MAILBOX` 发药水奖励）时，选的那一步停在奖励界面不报错，**领完奖励的那一步**才中止——这就是「延迟」的来历（实测）。
  2. **JUNGLE_MAZE_ADVENTURE 选 JOIN_FORCES**：`SafetyInNumbers()` 第一行就调 `NDebugAudioManager.Instance.Play`，同样的空引用，即时中止（实测）。
  3. **BATTLEWORN_DUMMY + CHOICES_PARADOX 之后不打战斗、跨 `reset` 泄漏**：触发条件不是事件本身，而是 **`peek` 试走进了一场「开战就弹选牌」的战斗**（原始复现那一步策略先调了 `peek event_options`）。试走把战斗回合循环挂在外壳的选牌上就恢复快照，这个回合循环永远不结束；`CombatManager` 是进程级单例，之后每场战斗都先等「上一场的回合循环死掉」，外壳等不到开战就把房间当成已处理完——于是此后（包括 `reset` 之后的新局）**一场战斗都不打**。直接选 SETTING_1（不先 `peek`）完全正常。最小复现：给 `CHOICES_PARADOX` → 地图上 `peek nodes` → 走进普通战房：没有战斗；同进程 `reset` 后的新局也不打战斗（实测）。机理是读码推断（第 3.3 节）。
- 前两个问题出错后同进程 `reset` 再跑一局**正常**（不泄漏，实测）；第三个**泄漏**（实测）。
- 没有发现其它会抛错的事件选项。读码扫了全部事件类里对界面单例的不判空调用，只有上面两处（第 4 节）。
- 存档比对：每次运行前后存档目录 5308 项、mods 目录 503 项、模组用户目录 75 项**全部无差异**（中途手动停掉的一次见第 7 节）。

## 1. 脚本与跑法

`python/laplace/checks/event_sweep.py`（只用标准库；外壳经 `guard.Guard`，运行前查游戏进程、前后比对存档目录）。在 `python/` 下：

```bash
# 全量走查（62 个事件 + 前置条件场景 + peek 场景），约 2 分钟
python3 -m laplace.checks.event_sweep --out ../target/event-sweep/<新目录>
# 只走几个事件（同时会跑这些事件的前置条件场景；peek 场景只在不带 --events 时跑）
python3 -m laplace.checks.event_sweep --out ../target/event-sweep/<新目录> --events DENSE_VEGETATION,JUNGLE_MAZE_ADVENTURE
# 只跑场景（含 peek 场景）
python3 -m laplace.checks.event_sweep --out ../target/event-sweep/<新目录> --scenarios-only
# 照一份局外轨迹重走到第 N 步，可在事件界面先 peek，再按第一个合法动作多走几步（自然路径复现用）
python3 -m laplace.checks.event_sweep --out ../target/event-sweep/<新目录> --replay <run>.macro.jsonl --until 167 --peek --extra 14
```

其它参数：`--gold`（缺省 300）、`--event-steps`（事件阶段上限，缺省 40）、`--post-steps`（之后阶段每段上限，缺省 80）、`--branch2`（每个首层选项平均最多分几条第二页路径，缺省 6）、`--no-scenarios`、`--no-leak-check`、`--catalog`（用现成静态目录）、`--dll` / `--repo`（换一个外壳构建做 A/B）。输出目录已有结果时拒绝运行（不覆盖）。

**输出**：`<out>/event-sweep.json`（`summary`：各类计数、问题清单、泄漏检查；`rows`：每条路径的全部步、战斗摘要、错误类型 / 消息 / 第一帧 / 距选项几步；`leak_checks`；`baseline_probe`；`guard`），`<out>/rows.jsonl`（边跑边写）。`--replay` 写 `<out>/replay.json`。复验时看 `summary.results_sweep` 与 `summary.problems`。

## 2. 走查怎么做

- **每个事件一个新外壳进程、一局新跑局**：角色按事件在静态目录里的次序轮换 IRONCLAD / SILENT / DEFECT / REGENT / NECROBINDER / FOOL，种子 `EVS-<事件ID>`，进阶 10。用简单策略走完第一个房间（调试命令要求已走过一格），`debug_grant_gold 300`，再按需满足前置条件，在地图上 `snapshot base`。
- **每条路径**：`restore base` → `debug_enter_event` → 选首层选项。选完如果还在同一事件、第二页有多个选项，第一条路径按第一个合法动作走第二页，其余第二页选项各分一条路径（每次都从 base 重来）；更深的事件页一律取第一个合法动作，其它界面（选牌、奖励、卡牌奖励、商店等）用简单策略，战斗 `solve_combat preset=auto`，事件阶段上限 40 步。
- **之后阶段**（抓延迟报错与「之后不再打战斗」）：回到地图后 `debug_enter_room Monster` 强制打一场普通战，再按简单策略自然走进下一个房间并走回地图。判据：强制战斗房没有解过战斗、自然走进战斗房没有战斗、地图没有合法动作。
- **分类**：`ok` / `error_immediate`（选项那一步出错）/ `error_delayed`（之后某一步出错，记距选项几步）/ `stuck`（非战斗界面没有合法动作，或超过步数上限）/ `event_combat_mismatch`（事件阶段的战斗终局摘要对不上）/ `after_anomaly` / `uncovered`（锁住或外壳不支持的选项）。走到死亡（`game_over`）算 `ok`，但之后阶段就没走到。
- **出错之后**：同进程 `reset` 一局固定的探针局（`IRONCLAD:EVS-LEAK-PROBE`：走完第一格 + 强制普通战 + 自然走一格），与干净进程里同一探针局比较（状态、备注、遭遇序列、观测里的生命 / 金币 / 牌组 / 遗物 / 药水 / 随机数计数）；然后换新进程继续。整份存档指纹不能跨进程比：同种子刚 `reset` 的两个进程只有 `ids/progressSha` 不同（实测），所以比的是观测摘要。
- **前置条件**（读码确认条件后用调试命令满足，跑在主走查里）：THE_FUTURE_OF_POTIONS 给 2 瓶药水（`IsAllowed` 要 ≥ 2，否则进去就结束）；RANWID_THE_ELDER 给药水 + 遗物 ANCHOR（药水、可交易遗物）；STONE_OF_ALL_TIME 给药水（LIFT）；SELF_HELP_BOOK 反复发卡牌奖励直到拿到能力牌（READ_ENTIRE_BOOK）；GRAVE_OF_THE_FORGOTTEN 同法拿到带消耗的牌（CONFRONT）。
- **场景**：DENSE_VEGETATION + TINY_MAILBOX（只走 REST）；BATTLEWORN_DUMMY + CHOICES_PARADOX（REGENT 全部三档、IRONCLAD 走 SETTING_1）；`peek nodes` 对照（无遗物）与 `peek nodes` + CHOICES_PARADOX（REGENT）。

**为什么不在走查里做 `peek event_options`**：调试命令进的事件房没有进房快照，`peek` 在房间里报 `peek_unsupported`（实测；`EnterDebugRoom` 把 `EntrySnapshot` 置空）。所以 `peek` 只能在地图上（`nodes`）或自然进的事件里试，后者用 `--replay` 做。

## 3. 问题与最小复现

### 3.1 DENSE_VEGETATION 选 REST：空引用（即时 / 延迟）

- **复现（实测）**：`--events DENSE_VEGETATION`。协议层最小步骤：`reset DEFECT EVS-DENSE_VEGETATION`（任意角色种子都行）→ 走完第一格 → `debug_enter_event DENSE_VEGETATION` → `step event:1:DENSE_VEGETATION.pages.INITIAL.options.REST` → 响应 `screen: aborted`，`aborted` 里是 `[ERROR] System.NullReferenceException … at MegaCrit.Sts2.Core.Models.Events.DenseVegetation.Rest()`。
- **延迟版（实测）**：先 `debug_grant_relic TINY_MAILBOX` 再进事件选 REST → 这一步返回 `rewards`（两瓶药水），没有错误；`reward:take:0:potion` 正常；`reward:take:1:potion`（距选项 2 步）才中止，异常同上。原始复现 `M0-IRONCLAD-04` 第 16 步时遗物里正是 TINY_MAILBOX，下一步 `reward:proceed` 中止，对得上。
- **原因（读码）**：`Rest()` 先 `await PlayerCmd.MimicRestSiteHeal`（走休息钩子；TINY_MAILBOX 在这里发药水奖励，外壳把奖励界面挂成决策点，泵在这里返回），之后 `NDebugAudioManager.Instance.Play(...)`、`NGame.Instance.ScreenRumble(...)` 都不判空。没有弹决策点的钩子时整段在同一次泵里跑完，即时出错；有时后半段等到奖励领完才续上，所以出错晚了几步。`peek event_options` 看不出来：`peek` 在选项那一步之后就读结果并恢复，续延还挂着、没跑到出错的地方。
- **事件 `EventUiStub` 为什么没管到（读码）**：`Core/ShellScreens.cs` 的 `EventUiStub.Targets` 只列了 Amalgamator、Trial、WaterfallOfObviousSecrets、PunchOff 四个事件；而且判断界面类型的 `IsUiType` 只认 `MegaCrit.Sts2.Core.Nodes*` 与 Godot 引用类型，`NDebugAudioManager` 在 `MegaCrit.Sts2.Core.Audio.Debug` 命名空间，即使把事件加进清单也不会被置空。
- **连带未覆盖**：REST 之后的第二页 FIGHT（事件战 `DenseVegetationEventEncounter`）走不到。
- **泄漏**：出错后同进程 `reset` 的探针局正常（实测，即时版与延迟版都查了）。
- **建议修法**：`EventUiStub.Targets` 加 `DenseVegetation`、`JungleMazeAdventure`（或改成扫 `MegaCrit.Sts2.Core.Models.Events` 下全部事件类，只给调用了界面方法的打补丁，与现在的 `CallsUi` 过滤相同）；`IsUiType` 加上 `MegaCrit.Sts2.Core.Audio`（至少 `NDebugAudioManager`）。`Play` 返回 int，置空后压 0，`Stop(0)` 也被置空，不影响逻辑。修完后用 `--events DENSE_VEGETATION` 复验（应全部 ok，并多出 REST → FIGHT 的事件战）。

### 3.2 JUNGLE_MAZE_ADVENTURE 选 JOIN_FORCES：空引用（即时）

- **复现（实测）**：`--events JUNGLE_MAZE_ADVENTURE`；协议层：`debug_enter_event JUNGLE_MAZE_ADVENTURE` → `step event:1:JUNGLE_MAZE_ADVENTURE.pages.INITIAL.options.JOIN_FORCES` → 中止，`NullReferenceException at MegaCrit.Sts2.Core.Models.Events.JungleMazeAdventure.SafetyInNumbers()`。
- **原因（读码）**：`SafetyInNumbers()` 第一句 `NDebugAudioManager.Instance.Play("hey.mp3")` 不判空（同事件的 SOLO_QUEST 里同样的调用包在 `NEventRoom.Instance?.VfxContainer != null` 的判断里，所以不出错）。
- **泄漏**：不泄漏（实测）。
- **建议修法**：同 3.1。

### 3.3 peek 试走进「开战弹选牌」的战斗后不再打任何战斗，并跨 reset 泄漏（原报告：BATTLEWORN_DUMMY + CHOICES_PARADOX）

- **直接走不出问题（实测）**：主走查里 BATTLEWORN_DUMMY 三档都正常（事件战真的打了，终局摘要一致，真游戏结局 `EndedWithoutOutcome`，之后强制普通战与自然走一格都正常）；带 CHOICES_PARADOX 的两个场景（REGENT 三档、IRONCLAD SETTING_1）也正常：选项之后先出开战选牌 `card_select`，选完开打，之后每场战斗前都正常弹选牌。
- **原始轨迹重走（实测）**：`--replay target/m0/full/heur3/logs/REGENT-M0-REGENT-03-Standard-A10-Balanced.macro.jsonl`（不入库）。
  - `--until 168`（照记录的动作重走到选 SETTING_1，**不 peek**）：出现开战选牌、事件战正常，之后宝箱、普通战都正常——问题不出现。用 M0 当时的外壳（d5701ea 的 `tools/` 单独构建，`--dll` 指过去）重走也一样不出现。
  - `--until 167 --peek`（在事件界面先 `peek event_options`，与原始轨迹第 168 步记录的 `peek_used: true` 相同）：`peek` 结果里 SETTING_1 停在 `card_select`，**SETTING_2 / SETTING_3 却直接是 `map`**（试走第一项之后就已经坏了）；接着选 SETTING_1 直接回到地图、没有事件战；走进 `2,5`（普通战房）直接回到地图、没有战斗——与原始报告逐步一致。
- **最小复现（实测）**：`--scenarios-only` 里的「peek nodes + CHOICES_PARADOX」：`reset REGENT EVS-PK1` → 走完第一格 → `debug_grant_relic CHOICES_PARADOX` → 地图上 `peek [{"kind":"nodes"}]`：第一个可走点 `0,1` 报 `screen: card_select`、`CombatRoom`，另两个普通战点 `3,1`、`5,1` 报 `MapRoom`（试走根本没进战斗房）；`restoredIdentical` 仍为 true → `step map:0,1` 直接回到地图、没有战斗 → 同进程 `reset IRONCLAD EVS-LEAK-PROBE`：第一格、强制普通战、自然走一格**全都没有战斗**。对照场景（同种子不给遗物）一切正常。
- **原因（读码推断，症状实测）**：
  1. CHOICES_PARADOX 在 `AfterPlayerTurnStart`（第 1 回合开始）里 `CardSelectCmd.FromSimpleGrid`，落到外壳的 `ShellCardSelector`，挂起成 `PendingCardSelect`（一个外壳自己的 `TaskCompletionSource`），这时战斗回合循环（`CombatManager._turnLoopTask`，`RunTurnLoopAfter → StartCombatInternal`）正等着它。
  2. `peek` 的 `BackTo` → `RunSnapshot.Restore`：`RunManager.CleanUp(graceful:false)`（里面 `CombatManager.Reset`）→ `DrainPending` → `ResetRoomState` → `ShellDecisions.Reset()`。`ShellDecisions.Reset()` 只把引用置空，**没有取消那个 TCS**；`CombatTurnState.Cancel()` 也碰不到外壳的 TCS，所以回合循环永远挂着，`_turnLoopTask` 永远不完成。
  3. 下一场战斗的 `AfterCombatRoomLoaded` → `RunTurnLoopAfter(上一个 _turnLoopTask)` 先 `WaitForPreviousTurnLoopToFinish`（等上一场的循环死掉，真实时间上限 10 s），这期间 `IsInProgress` 还是假（在 `StartCombatInternal` 里才置真）。外壳的泵看到「动作任务完成、不在战斗中、执行器空闲」就返回，界面判断落到 `map`，`EnsureRoomExited` 把这个战斗房当成处理完离开。每一场新战斗又把自己的循环接在上一个挂起的循环后面，所以从此一场都开不起来；首领房也一样，于是走到首领格时出现「地图界面、没有合法动作」（原始报告第 196 步）。
  4. `CombatManager.Instance` 是进程级单例，`reset`（`CleanUpRun`）不会把挂起的 `_turnLoopTask` 换掉，所以同进程后面每一局都坏；换新进程就好。
- 同一机理也会出现在任何「开战期间弹出的外壳决策点 + 试走后恢复」上（推断）：别的开战选牌遗物 / 牌、恐惧模式知识恶魔领域的开战二选一（第二幕每场战斗）在 `peek nodes` 或 `peek event_options` 里都可能触发。没有逐个实测。
- **建议修法**（外壳，`tools/laplace-host/`）：
  1. `Core/ShellScreens.cs` 的 `ShellDecisions.Reset()`：丢弃前对挂起的决策点取消任务——`CardSelect?.Tcs.TrySetCanceled()`，卡牌奖励、卡包、Crystal Sphere 的挂起同理。`ShellSnapshot.cs` 的 `RunSnapshot.Restore` 与 `ShellDriver.CleanUpRun` 里要在 `CombatManager.Reset`（让 turnState 变成非 live，回合循环按「被取消、战斗已拆」正常退出）之后、`Loop.DrainPending()` 之前做这一步（或取消后再排一次队列），让挂着的回合循环在恢复期间就地退出。
  2. 兜底：恢复 / `reset` 之后检查 `CombatManager.Instance.DebugOnlyCurrentTurnLoopTask` 为空或已完成，否则以明确的错误中止（如 `stale_turn_loop`），不要带着它继续。
  3. 兜底：`ShellDriver.Pump` / `Screen()` 在当前房间是未结束的 `CombatRoom`、却既不在战斗中也没有奖励时，不要当成 `map`，应中止（「进了战斗房但战斗没开始」）。这样即使有别的原因卡住回合循环，也会立刻暴露，而不是静默跳过所有战斗。
  4. 修完后复验：`--scenarios-only`（「peek nodes + CHOICES_PARADOX」应为 ok、泄漏检查为 false），以及上面的 `--replay … --until 167 --peek`。
  - **处理情况（2026-12-02）**：第 1 条由 d4272f7 / 9fe4ac6（恢复快照与 reset 前收尾挂起的决策点，用「不选」而不是取消）做了；第 2、3 条兜底在分支 `fix/shell-round2` 做了：恢复 / reset 后回合循环没结束 → 中止 `stale_turn_loop`；进了战斗房却没开战 → 中止 `combat_not_started`（`protocol.md` 第 6.1 节，回归自检 `checks/combat_not_started.py`）。
- **对 M0 驱动的含义**：策略侧的绕法（非正常结束后换进程）挡不住这个问题——这里没有任何报错，局是「正常」走下去的，只是不打战斗。修好之前，带开战弹选牌的局面里别调 `peek`（或在 `peek` 后检查「下一场战斗是否真的开打」）。

## 4. 总表（主走查，`target/event-sweep/final/event-sweep.json`）

`→` 表示第二页分支（第一条路径的第二页按第一个合法动作走，不另列）。「阵亡」= 按第一个合法动作 / 简单策略走到了死亡，之后阶段没走到。[前置] 见第 2 节。

| 事件 | 角色 | 选项：结果 |
|---|---|---|
| AROMA_OF_CHAOS | IRONCLAD | LET_GO ok；MAINTAIN_CONTROL ok |
| BYRDONIS_NEST | SILENT | EAT ok；TAKE ok |
| DENSE_VEGETATION | DEFECT | TRUDGE_ON ok；**REST 即时抛错**（3.1） |
| JUNGLE_MAZE_ADVENTURE | REGENT | SOLO_QUEST ok；**JOIN_FORCES 即时抛错**（3.2） |
| LUMINOUS_CHOIR | NECROBINDER | REACH_INTO_THE_FLESH ok；OFFER_TRIBUTE ok |
| MORPHIC_GROVE | FOOL | GROUP ok；LONER ok |
| SAPPHIRE_SEED | IRONCLAD | EAT ok；PLANT ok |
| SUNKEN_STATUE | SILENT | GRAB_SWORD ok；DIVE_INTO_WATER ok |
| TABLET_OF_TRUTH | DEFECT | DECIPHER_1 ok；SMASH ok；DECIPHER_1 → GIVE_UP ok |
| UNREST_SITE | REGENT | REST ok；KILL ok |
| WELLSPRING | NECROBINDER | BOTTLE ok；BATHE ok |
| WHISPERING_HOLLOW | FOOL | GOLD ok；HUG ok |
| WOOD_CARVINGS | IRONCLAD | BIRD ok；SNAKE ok；TORUS ok |
| ABYSSAL_BATHS | SILENT | IMMERSE ok（一直 LINGER 到阵亡）；ABSTAIN ok；IMMERSE → EXIT_BATHS ok |
| DROWNING_BEACON | DEFECT | BOTTLE ok；CLIMB ok |
| ENDLESS_CONVEYOR | REGENT | CLAM_ROLL ok；OBSERVE_CHEF ok；CLAM_ROLL → LEAVE ok |
| PUNCH_OFF | NECROBINDER | NAB ok；I_CAN_TAKE_THEM ok（事件战终局一致，阵亡） |
| SPIRALING_WHIRLPOOL | FOOL | OBSERVE ok；DRINK ok |
| SUNKEN_TREASURY | IRONCLAD | FIRST_CHEST ok；SECOND_CHEST ok |
| DOORS_OF_LIGHT_AND_DARK | SILENT | LIGHT ok；DARK ok |
| TRASH_HEAP | DEFECT | DIVE_IN ok；GRAB ok |
| WATERFALL_OF_OBVIOUS_SECRETS | REGENT | ENTER ok；ENTER → BEAT_UP ok；ENTER → NEGOTIATE ok |
| WATERLOGGED_SCRIPTORIUM | NECROBINDER | BLOODY_INK ok；TENTACLE_QUILL ok；PRICKLY_SPONGE ok |
| WUPPY_IN_TROUBLE | FOOL | HELP_IMMEDIATELY ok；BE_CAUTIOUS ok；IGNORE ok |
| AMALGAMATOR | IRONCLAD | COMBINE_STRIKES ok；COMBINE_DEFENDS ok |
| BUGSLAYER | SILENT | EXTERMINATION ok；SQUASH ok |
| COLORFUL_PHILOSOPHERS | DEFECT | NECROBINDER ok；REGENT ok；FOOL ok |
| COLOSSAL_FLOWER | REGENT | EXTRACT_CURRENT_PRIZE_1 ok；REACH_DEEPER_1 ok；REACH_DEEPER_1 → REACH_DEEPER_2 ok |
| FIELD_OF_MAN_SIZED_HOLES | NECROBINDER | RESIST ok；ENTER_YOUR_HOLE ok |
| INFESTED_AUTOMATON | FOOL | STUDY ok；TOUCH_CORE ok |
| LOST_WISP | IRONCLAD | CLAIM ok；SEARCH ok |
| SPIRIT_GRAFTER | SILENT | LET_IT_IN ok；REJECTION ok |
| THE_LANTERN_KEY | DEFECT | RETURN_THE_KEY ok；KEEP_THE_KEY ok（事件战终局一致，阵亡） |
| ZEN_WEAVER | REGENT | BREATHING_TECHNIQUES ok；EMOTIONAL_AWARENESS ok；ARACHNID_ACUPUNCTURE ok |
| BATTLEWORN_DUMMY | NECROBINDER | SETTING_1 / 2 / 3 ok（事件战终局一致） |
| GRAVE_OF_THE_FORGOTTEN [前置] | FOOL | CONFRONT ok；ACCEPT ok |
| HUNGRY_FOR_MUSHROOMS | IRONCLAD | BIG_MUSHROOM ok；FRAGRANT_MUSHROOM ok |
| REFLECTIONS | SILENT | TOUCH_A_MIRROR ok；SHATTER ok |
| ROUND_TEA_PARTY | DEFECT | ENJOY_TEA ok；PICK_FIGHT ok |
| SHRINE_OF_THE_WARLORD | REGENT | TAKE_WEAPON ok；TAKE_SHIELD ok；TAKE_WINGS ok |
| THERMAE_NONUPEIPE | NECROBINDER | THERMAL_BATHS ok；PRIVATE_OASIS ok；DRINK_WATERS ok |
| TINKER_TIME | FOOL | CHOOSE_CARD_TYPE ok；CHOOSE_CARD_TYPE → SKILL ok |
| TRIAL | IRONCLAD | ACCEPT ok；REJECT ok；ACCEPT → INNOCENT ok |
| BRAIN_LEECH | SILENT | SHARE_KNOWLEDGE ok；RIP ok |
| CRYSTAL_SPHERE | DEFECT | UNCOVER_FUTURE ok；PAYMENT_PLAN ok |
| DOLL_ROOM | REGENT | RANDOM ok；TAKE_SOME_TIME ok；EXAMINE ok；TAKE_SOME_TIME → BING_BONG ok；EXAMINE → BING_BONG ok；EXAMINE → DAUGHTER_OF_THE_WIND ok |
| FAKE_MERCHANT | NECROBINDER | （进去是 `fake_merchant` 界面）买 / 离开 ok |
| MUSEUM_OF_TORTURE | FOOL | CONTINUE ok |
| POTION_COURIER | IRONCLAD | GRAB_POTIONS ok；RANSACK ok |
| RANWID_THE_ELDER [前置] | SILENT | POTION ok；GOLD ok；RELIC ok |
| RELIC_TRADER | DEFECT | PROCEED ok |
| ROOM_FULL_OF_CHEESE | REGENT | GORGE ok；SEARCH ok |
| SELF_HELP_BOOK [前置] | NECROBINDER | READ_THE_BACK ok；READ_PASSAGE ok；READ_ENTIRE_BOOK ok |
| SLIPPERY_BRIDGE | FOOL | OVERCOME ok；HOLD_ON_0 ok；HOLD_ON_0 → HOLD_ON_1 ok |
| STONE_OF_ALL_TIME [前置] | IRONCLAD | LIFT ok；PUSH ok |
| SYMBIOTE | SILENT | APPROACH ok；KILL_WITH_FIRE ok |
| TEA_MASTER | DEFECT | BONE_TEA ok；EMBER_TEA ok；TEA_OF_DISCOURTESY ok |
| THE_FUTURE_OF_POTIONS [前置] | REGENT | POTION（两项）ok |
| THE_LEGENDS_WERE_TRUE | NECROBINDER | NAB_THE_MAP ok；SLOWLY_FIND_AN_EXIT ok |
| THIS_OR_THAT | FOOL | PLAIN ok；ORNATE ok |
| WAR_HISTORIAN_REPY | IRONCLAD | UNLOCK_CAGE ok；UNLOCK_CHEST ok |
| WELCOME_TO_WONGOS | SILENT | BARGAIN_BIN ok；FEATURED_ITEM ok；MYSTERY_BOX ok；LEAVE ok |

场景（同一次运行）：DENSE_VEGETATION + TINY_MAILBOX 的 REST **延迟抛错**（距选项 2 步）；BATTLEWORN_DUMMY + CHOICES_PARADOX 四条路径 ok；peek nodes 对照 ok；**peek nodes + CHOICES_PARADOX 之后行为异常、泄漏**。

事件阶段的战斗共 5 场（PUNCH_OFF、THE_LANTERN_KEY、BATTLEWORN_DUMMY 三档），终局摘要全部一致；之后阶段 280 场战斗，终局摘要全部一致。

**读码交叉核对**：在反编译的全部事件类里找对界面单例（`N*.Instance`）的调用，除已置空的四个事件外，不判空的只有 `DenseVegetation.Rest`、`JungleMazeAdventure.SafetyInNumbers`（即上面两个问题）；`DenseVegetation.TrudgeOn`、`JungleMazeAdventure` 的 SOLO_QUEST 包在容器判空里；`DollRoom` 的环境音包在 `TestMode.IsOff` 里（外壳在测试模式）；其余都是 `?.`。事件之外，`DigRestSiteOption.DoLocalPostSelectVfx` 也不判空，但只由界面节点 `NRestSiteRoom` 调用，外壳走不到。只扫了 `N*.Instance` 这一种写法。

## 5. 未覆盖

- **先古之民**（NEOW、VAKUU、OROBAS、TANX、PAEL、TEZCATARA、DARV、NONUPEIPE）与 **THE_ARCHITECT**：不在 `ModelDb.AllEvents` 里（读码：先古之民在 `AllAncients`），`debug_enter_event` 进不去，静态目录的 62 个事件里也没有。冒烟与小样的正常跑局里走过（见 `host/run-smoke.md`），本轮没有逐项走。
- **DENSE_VEGETATION REST → FIGHT** 与其事件战：被 3.1 挡住。
- **外壳不支持、不出现在合法动作里的**：TRIAL 的 REJECT → DOUBLE_DOWN（放弃本局确认框）、FAKE_MERCHANT 扔污秽药水开战（`protocol.md` 第 10 节）。
- **只走了第一个合法动作的深层**：第三页及更深的事件页、事件里的选牌 / 卡牌奖励的具体挑哪张、CRYSTAL_SPHERE 的点格顺序都只走了一种。
- **阵亡后没走之后阶段**：ABYSSAL_BATHS 的 IMMERSE（一直 LINGER）、PUNCH_OFF 的 I_CAN_TAKE_THEM、THE_LANTERN_KEY 的 KEEP_THE_KEY（事件战本身比较过、一致）。
- **只在第一幕、第 2 层试**：事件在别的幕、别的生命 / 牌组下的分支（例如数值随幕变化、生命阈值）没有覆盖；调试命令改不了生命值。
- **`peek event_options` 没有逐事件试**：调试入口进的事件房不能 `peek`（第 2 节）；只在 `--replay` 的自然路径上试了 BATTLEWORN_DUMMY。
- 恐惧模式没有走查。

## 6. 顺带发现

- `peek nodes` 在 3.3 的局面里返回的结果本身就错（后面的普通战点报 `MapRoom`），但 `restoredIdentical` 仍是 true——存档层面恢复是对的，坏的是进程里的 `CombatManager` 状态，现有的 `peek` 自检比对不到。
- 整份存档指纹（`fingerprint`）含 `ids/progressSha`，同种子刚 `reset` 的两个进程这一项就不同（实测），所以「不同进程各自从 `reset` 走同一路」不能用指纹比；从导出的快照跨进程恢复（`snapshot_consistency` 的做法）不受影响。未查 progress 里具体哪一项不同。
- 调试入口进的事件房不能 `peek`（`EnterDebugRoom` 把进房快照置空）。如果以后要用走查脚本顺带核对 `peek event_options` 与实走是否一致，需要 `debug_enter_event` 也取一份进房快照。

## 7. 存档比对与运行记录

本轮所有外壳运行前都查了 `pgrep -x "Slay the Spire 2"`（没有游戏进程），每次运行都在 `Guard` 里：存档目录 5308 项、mods 目录 503 项、模组用户目录 75 项，**前后全部无差异**。其中一次试跑（前置条件选牌的脚本死循环）是手动停掉的，那次没有走到 `Guard` 的退出比对；事后查存档目录里当天 22:00 之后修改过的文件：没有。

运行产物在 `target/event-sweep/`（不入库）：`final/`（本文数据）、`replay-regent03/`、`replay-regent03-old-d5701ea/`、`replay-regent03-peek/`（3.3 的重走），其余是调脚本时的试跑。

## 8. 没有验证的东西

- 3.3 的机理（挂起的选牌 TCS → 回合循环不结束 → 后续战斗在 `WaitForPreviousTurnLoopToFinish` 里等）是读码推断，没有在外壳里加日志或断点确认；建议修法也没有试过。
- 别的「开战期间决策点 + 试走」来源（其它开战选牌、恐惧模式知识恶魔领域）是否同样触发：推断会，没测。
- 正式游戏里的对应行为：全部没有对照。
