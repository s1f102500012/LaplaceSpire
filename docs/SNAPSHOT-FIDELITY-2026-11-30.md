# 状态导出 → 再导入的保真度（2026-11-30）

对象：`sts2_kernel::snapshot::export_live_state` / `import_live_state`（`sts2-kernel/src/snapshot.rs`），以及 `sts2 new → solve/step`、锁步对拍、宿主求解入口这几条走它的路径。只读码和做实验，没有改任何已入库文件。

记号：**A** = 场景直接建局（`scenario::build`）的状态；**B** = A 导出再导入；**C** = B 再导出再导入。搜索参数一律束宽 60、节点 20000、DOP 1、`time_budget_ms = 0`。节点数、转移数是确定性的，以它们为准。「实测」= 跑过驱动；「读码」= 只看了代码。

## 结论速览

| 问题 | 根因 | 影响 | 依据 |
|---|---|---|---|
| 现象 1：直接求解 vs `new` 后求解，节点数不同 | ① 升级后费用变低的牌带一个**空的 `CardExtension`**，导入时被丢掉（`ext_index` 由 `Some` 变 `None`）；② `act_index` 导入后固定为 0 | ① 只改变搜索（打包编码 / 去重键不同）；② Boss 房改变评估分，另外改变战斗中途新生成怪物的 RNG 种子 | 实测 |
| 现象 2：开局待选项丢失 | `BattleState.pending` 不在 `LiveStateJson` 里，导入时写死 `None` | 会改变战斗结算：导出的是「回合开始做到一半」的状态，选择和后续遗物都不会再执行 | 实测 |
| 现象 3：宿主元数据 | 上游 C# 抓取的 `RustKernelLiveStateDto` 没有 9 个顶层字段；`act_index/map_col/map_row` 连 `LiveStateJson` 都没有 | 前者靠 `host_wire.rs` 并入；后三项只有求解入口在导入后补写，`step` 入口补不了 | 读码 + 锁步文档实测 |
| 新发现：逐步往返时牌柄漂移 | `next_card_handle` 不导出，导入时按「现存牌最大柄 + 1」重算；`removed_from_state` 的牌导出时被过滤，最大柄可能变小 | 会改变战斗结算：之后新生成的牌柄号整体错一位，按柄号回放的动作打到别的牌上 | 实测 |

**信息丢在哪一步**：8 个根的 `export(A)` 与 `export(B)` 逐字节相同，B 与 C 的 `Debug` 输出也完全相同（实测）。所以丢失都发生在**第一次导出**（`LiveStateJson` 根本不带这些字段）或**第一次导入的重算**；JSON 一旦生成，后续往返是稳定的。

## 现象 1：搜索结果不同（实测）

### 各根结果

| 根 | A 节点 / 转移 | B 节点 / 转移 | 动作序列 | 房间 / 幕 | 空牌扩展数 | 原因 |
|---|---|---|---|---|---|---|
| q013-o058 queen boss | 3050 / 11905 | 3066 / 12106 | 相同（分数不同） | Boss / 2 | 4 | ① + ② |
| q011-o046 test-subject boss | 11477 / 390682 | 10860 / 436239 | 不同（89 对 90 步） | Boss / 2 | 8 | ① + ② |
| q001-q10 knights elite | 5281 / 26391 | 4693 / 25033 | 不同 | Elite / 2 | 2 | ① |
| q012-o051 phrog-parasite elite | 3773 / 11104 | 3773 / 11101 | 不同 | Elite / 0 | 2 | ① |
| q009-o037 scrolls normal | 8219 / 252095 | 相同 | 相同 | Monster / 2 | 0 | 不受影响 |
| silent-two-enemies | 2996 / 12721 | 相同 | 相同 | Monster / 0 | 0 | 不受影响 |
| q001-q07 aeonglass boss | 5707 / 71522 | 4812 / 42299 | 58 步 对 2 步 | Boss / 2 | 0 | 现象 2（pending） |
| q003-o006 soul-nexus elite | 5736 / 162704 | 6794 / 450516 | 16 步 对 30 步 | Elite / 2 | 2 | 现象 2 为主 |

各根胜负都没变；o058 的 A、B 动作序列相同但总分不同（9999605000 对 9999335000），差的正是 Boss 房的幕评估。

### 二分（把 B 的字段组换回 A 的值，看节点数）

| 根 | 只换 `act_index` | 只换 `cards`（含空扩展） | `act_index` + `cards` + 缓存 | A 去掉空扩展并把幕设为 0 |
|---|---|---|---|---|
| o058 | 3068 / 12017（≠） | 3066 / 12106（= B） | 3050 / 11905（**= A**） | 3066 / 12106（**= B**） |
| o046 | 13106 / 324662（≠） | — | 11477 / 390682（**= A**） | 10860 / 436239（**= B**） |
| q10 | = B | — | **= A** | **= B** |
| o051 | = B | — | **= A** | **= B** |

- 最小集合就是 { 空 `CardExtension`，`act_index` }：正反两个方向都能把节点数、转移数、动作哈希完全对上。
- 只换 `cards` 不够，是因为 B 的静态上下文在导入时已按「无扩展」算好了 `root_initial_cards` / `root_initial_card_hook_mask`，并标 `card_meta_dirty = CLEAN`，搜索直接信这份缓存。把缓存也换回（或令 `deck_dirty`、`card_meta_dirty` 失效）才生效。
- 静态上下文里其余的 `root_*` 缓存（A 为默认值，由搜索入口 `coordinator.rs:9176–9282` 补算；B 由导入预先算好，`root_deck_prefix_len` 为 31 而非 0 等）单独替换后**节点数不变**，属于纯性能差异。
- 把 A 的 `actIndex` 改成 0（`rev:ctx_act`）得 3054 / 12126，与用户观察到的 3054 一致：剩下的差就是空扩展。

### 两个原因的作用路径

**① 空 `CardExtension`**
- 来源：`scenario.rs` 在开战前调用 `card_cmd::upgrade`；升级使费用下降（实测是 `BodySlam+`、`Abundance+`）时，`commands/card.rs:373` 调 `state.card_ext_mut(card)` 去改局部费用修正，而 `card_ext_mut`（`state.rs:5742–5771`）发现没有扩展就先**推入一个空扩展**。开战复制战斗牌时扩展跟着复制，所以每张这样的牌 2 份。
- 导入时 `snapshot.rs:1017–1026` 只为非空扩展分配 `ext_index`，空的被丢掉。
- 对结算：空扩展没有任何内容；内核里读 `ext_index.is_some()` 的地方（`card_pile.rs:56/116/679/762`、`engine.rs:2710`）都是保守的钩子缓存判断，`rollout.rs:2684` 有 `debug_assert` 保证两条质量分支结果相同。读码判断不改变结算；o058 胜负、掉血、动作序列都相同，与此一致。
- 对搜索：`pack_state` 写入 `ext_index.is_some()`（`packer.rs:2222/2279/2337/6045/6094/6260`），实测 A 与「去掉空扩展的 A」打包后分别为 2704 / 2688 字节，不相等 → 置换表哈希不同；另外进入 rollout 去重键（`rollout.rs:2485`）与根卡牌钩子掩码（`coordinator.rs:9267`）。于是展开顺序、去重、节点数都变。
- 真游戏抓取的状态不会有这种空扩展：这是场景建局路径独有的伪影，B 反而更「干净」。

**② `act_index`**
- 导入写死 0（`snapshot.rs:1344–1346`，`map_col/map_row` 同样）；`LiveStateJson` 没有对应字段，导出也带不出去。
- 对搜索：`eval.rs:2159` 起，Boss 房 `act_index < 2` 判为 `BossHpRelief::ActClearHeal`（打完会回血，掉血不那么重要），`≥ 2` 为 `RunEnding`；`eval.rs:589` 最终 Boss 不计药水奖励。所以只影响 Boss 房的评估（o058、o046），对 Monster / Elite 房不起作用（o037 幕 2 但不受影响）。
- 对结算：战斗中途新生成怪物的 RNG 种子是 `run 种子 + map_col + map_row + act_index + combat_id`（`commands/creature.rs:644–648`）。逐步往返实验在 `q001-q08 ovicopter`（幕 1）与 `q008-o035 fabricator`（幕 2）上实测到新生成怪物的 `monster.rng` 与连续推进不同（见下节）。

### 逐步往返（walk，实测）

对全部 67 个场景（64 个社区语料 + 3 个示例），用节点 2000 的搜索结果作动作序列：X 连续推进，Y 每步后 export→import，比较每步的导出 JSON。

| 结果 | 根数 | 说明 |
|---|---|---|
| 全程导出一致 | 60 | |
| `encounterIsWeak` false → true | 4 | 场景 ID 以 `_WEAK` 结尾，`scenario.rs` 写死 `false`，导入时按后缀改成 `true`（`snapshot.rs:1328`）；只在 Blitz 模式的评估里用到（`eval.rs:610`），标准模式无影响 |
| 新生成怪物的 RNG 不同 | 2 | ovicopter、fabricator，原因 ② |
| 牌柄整体错一位，**终局不同** | 1 | `q010-o045 louse-progenitor`：第 8 步后 X 里有一张 `removed_from_state` 的牌（柄 43，Aggression），导出被过滤；Y 重导入后 `next_card_handle` = 52，X 为 53。此后新牌柄号错一位，第 9 步「打出柄 N」在 Y 里是另一张牌：X 赢了，Y 没赢 |

## 现象 2：开局待选项（实测 + 读码）

- 存放位置：`BattleState.pending: Option<PendingContinuation>`（`continuation.rs:125`），内含 `ChoiceRequest`（可序列化）和续行帧 `ContinuationFrame`（不可序列化，含内部钩子监听者编号 `HookListener` 和内部断点号，如 `AfterPlayerTurnStartResume { paused_listener: Relic(22), remaining_listeners: [Relic(26)], … }`）。
- `LiveStateJson` 没有对应字段；`import_live_state` 写死 `pending: None`（`snapshot.rs:1509`）。所以既不能导出也不能恢复。
- 后果（实测）：
  - o006 在回合开始时停在赌博筹码（GamblingChip）的选牌上，排在它后面的令人困惑的谜盒（VexingPuzzlebox，`Relic(26)`）尚未触发；q07 停在烤手套（ToastyMittens）上。导出的状态 `phase = Start`，选择和剩余回合开始效果都**永远不会执行**。
  - `sts2 step` 首步 `ResumeChoice` 报 `no pending choice to resume`（`engine.rs:1468–1471`），用 `target/queen-rel/release/sts2` 复现。
  - 直接对 B 求解得到的是另一场战斗：o006 A 16 步 / B 30 步，q07 A 58 步 / B 只有「结束回合 ×2」。
- `step` 链式调用同样受害：`step_oracle_json` 遇到 `NeedsChoice` 会把状态导出并在响应里另给 `pendingChoice`，但下一次请求导入时 pending 已没了。一次请求里把选择一并带上（`choices` 或连续 `ResumeChoice`）没问题。
- 上游怎么处理：`InCombatRustKernelEligibility.cs:160–165` 要求 `pcs.Phase == PlayerTurnPhase.Play`，否则判 `live_combat_precondition` 不准入（交回 C# 的 HotKernel）。抓取器 `InCombatLiveStateCapturer*.cs` 和 `RustKernelLiveStateDto`（`InCombatRustKernelContracts.cs:283–314`）都没有任何 pending 字段；`host_wire.rs` 也没有。即：上游设计上**只在出牌阶段、没有待选项时**抓状态，停在选择界面的状态根本不会送进 Rust 内核。

## 现象 3：宿主元数据（读码；影响见 `docs/LOCKSTEP-2026-11-30.md` 实测）

| 字段 | `LiveStateJson` 有吗 | 上游 C# 抓取 DTO 有吗 | 宿主求解入口怎么补 | Rust 读者（影响结算？） |
|---|---|---|---|---|
| `characterId` | 有 | 无 | `host_wire.rs:1580` 并入 | 角色池、角色相关逻辑（是） |
| `ascension` | 有 | 无 | `:1581` | 进阶难度（是，锁步 11/50 根生命不同） |
| `gameMode` | 有 | 无 | `:1582` | Dread / Blitz（是） |
| `dominionId` | 有 | 无 | `:1583` | 统御模型钩子（是） |
| `runModelIds` | 有 | 无 | `:1584–1594`，滤掉 `MULTIPLAYER_SCALING` | 跑局模型钩子（是） |
| `encounterIsWeak` | 有 | 无 | `:1595` | Blitz 评估、`dread_blitz.rs:155`（Blitz 才有） |
| `initialEncounterMonsterCount` | 有 | 无 | `:1596` | 缺省时导入用 `enemyHandles.len()` 代替（可能不同） |
| `totalFloor` | 有 | 无 | `:1597` | `colorless_special.rs:2707` 高塔（TheTower）伤害 = 每层伤害 × 总层数（是） |
| `hasMurderousModifier` | 有 | 无 | `:1598` | 是 |
| `actIndex` / `mapCol` / `mapRow` | **无** | 无（在 `InCombatRustHostMetadata` 里） | 导入后写 `static_ctx`（`:1624–1629`） | 新生成怪物 RNG 种子（是）；Boss 评估（搜索） |
| `priorBattleHpLost`、`isNonFinalAct3Boss`、`initialBrightestFlameMaxHpSpent`、`potionRewardReplacementHpCredit` | 不是状态，是搜索策略 | 无 | 进 `SearchPolicy` | 只影响搜索；`sts2 solve` 用默认值 |

- 前 9 项：Rust 自己导出→导入是**保真**的（`export_live_state` 会写），问题只在于上游抓取 DTO 不带，必须并入。
- `actIndex/mapCol/mapRow`：Rust 导出也带不出去，所以 `sts2 new`、`sts2 step`、锁步对拍的 `step` 入口一律变成 0，只有宿主求解入口补写。

## 对「逐字相同」验收的影响与操作规则

**规则：做 `compare --exact` 验收时，改动前后必须用同一种输入形式——要么都用场景文件，要么都用同一份 `sts2 new` 导出的根状态 JSON；不能一边场景、一边根状态，也不能拿场景跑出来的结果去对另一个人用导出根跑出来的结果。** 原因：两种形式在 64 个社区根里至少有 5 个（有升级后降费牌或是幕 2 Boss）节点数和动作序列不同，与改动本身无关。

补充：
- 根状态 JSON 本身是稳定的（导出→导入→再导出逐字节相同），所以「先 `new` 出一份根、以后都用这份」是可复现的。
- 场景根停在待选项上（q07、o006 等）时，只能用场景形式；`new` 出来的根是另一场战斗。
- 用 `step` 逐步推进时，一次请求里带完整动作序列，不要「每步导出、再喂回去」——那样会丢 `act_index`、漂牌柄、丢 pending。

## 让往返保真需要改哪里（建议，未动手）

### 只改 `sts2-cli` 就能做到

| 问题 | 做法 | 工作量 |
|---|---|---|
| 空 `CardExtension`（现象 1 ①） | `scenario::build` 开战后清掉空扩展并重新编号（与导入行为一致）；或者 `new`/`solve` 一律先 export→import 再用，场景与根状态从此同形 | 小（十几行） |
| `act_index/map_col/map_row` 丢失 | `new` 另写一份侧车元数据（如 `root.meta.json` 或在 JSON 顶层加 `x-sts2Meta`，读取时剥掉再 `serde` 解析），`load_root` 导入后用 `Arc::make_mut` 补写，照 `host_wire.rs:1624–1629`；`step` 同理，但 `step` 调的是 `sts2_combat_rs::step_oracle_json`，要改成在 CLI 里自己导入、补写、调 `CombatEngine` | 中（`step` 要复刻 `sts2-ffi/src/lib.rs:119–237` 约 120 行） |
| `encounterIsWeak` | `scenario.rs` 按 `_WEAK` 后缀置 `true`（与导入一致，也与真游戏 `IsWeak` 一致） | 很小 |
| 待选项（现象 2） | `new` 遇到 `pending` 时拒绝导出并提示；或侧车里记「场景文件 + 已执行动作」，`step`/`solve` 读到侧车就重建局再重放到同一位置（确定性重放） | 小（拒绝）/ 中（重放） |
| 牌柄漂移 | 侧车里记 `nextCardHandle`（以及 `nextPowerHandle`、`nextAttackId`），导入后补写；或 CLI 的逐步工具不做中途往返 | 小 |

### 必须改上游包（`sts2-kernel` 的 `snapshot.rs`，连带上游 C# 抓取器）

| 字段 | 改法 | 工作量 |
|---|---|---|
| `act_index/map_col/map_row` | `LiveStateJson` 加三个 `#[serde(default)]` 字段，导入写入 `static_ctx`，导出写出；C# DTO 同步（或继续由宿主并入） | 小 |
| `next_card_handle` / `next_power_handle` / `next_attack_id` | 加 `#[serde(default)]` 字段，导入时取 `max(给定值, 现算值)` | 小 |
| `pending` | 给 `PendingContinuation` / 15 种 `ContinuationFrame` 定义可序列化格式；`HookListener` 是按下标的内部引用，需要连同监听者表一起稳定化；断点号是内部协议 | 大，而且与上游「只在出牌阶段抓」的设计相悖，不建议 |
| 空扩展 | 导入时保留空扩展会与真游戏抓取的语义分叉，不建议；应在场景侧去掉（见上） | — |
| `semantic_history` 的 5 个汇总计数（`prior_player_unblocked_hits` 等） | 加到 `SemanticHistoryDto`。目前只有搜索内部（`compact_turn_history = true`）才会产生非零值，现有路径不触发 | 小，低优先 |
| `combat_generated_potion_mask` | 加到 `PlayerDto`；只影响搜索对药水的计价 | 小，低优先 |

## 待并入已知问题

本次没有找到「内核行为与 v0.114.0 原版数值不同」的新条目：以上问题都出在快照格式或我们自己的场景建局，不是内核把原版规则算错了。下面一条与臂甲同属「导入路径造成与原版不一致」，是否收进 `KNOWN-ISSUES.md` 请定夺（`docs/LOCKSTEP-2026-11-30.md` 已把它记为已知限制）：

### 新生成怪物的随机种子（官方中文名不适用） MonsterSpawnSeed（快照导入）

- **Rust 位置**：`sts2-kernel/src/commands/creature.rs:644–648` 用 `static_ctx.map_col + map_row + act_index` 算新生成怪物的 RNG 种子；`sts2-kernel/src/snapshot.rs:1344–1346` 导入时把这三项写死为 0，`LiveStateJson` 没有对应字段
- **Rust 值**：从导入的状态推进时（`sts2 step`、`sts2 new` 之后的 `solve/step`、锁步对拍），战斗中途生成的怪物用 `run 种子 + combat_id` 作种子
- **原版值**：真游戏用当前地图坐标与幕序号参与种子（上游宿主求解入口 `sts2-ffi/src/host_wire.rs:1624–1629` 导入后补写这三项，以对齐原版）
- **影响判断**：会改变战斗结果。逐步往返实验在 `q001-q08-ironclad-ovicopter-normal`（幕 1）和 `q008-o035-silent-fabricator-normal`（幕 2）上实测到新生成怪物的 `monster.rng` 不同，招式选择随之可能不同；只有宿主求解入口不受影响
- **来源**：快照保真度调查 2026-11-30，`target/fidelity-driver`（`walk` 模式）；见 `docs/SNAPSHOT-FIDELITY-2026-11-30.md`

## 没查清的地方

- 空扩展通过哪一处读者造成第一次分叉，没有细到单个函数（只确认打包编码不同，rollout 去重键与根钩子掩码也读它）。
- `removed_from_state` 的牌除了柄号漂移，导出时被过滤后，其它地方（私有字段里的 `CardHandle`、`cloneOfHandle`、`damageHistory.cardSourceHandle`）若还引用它，会成为悬空引用。只读码，没有构造实例。
- 列为「只在动作中途非零，动作边界无害」的字段（`is_starting`、`attacking_creatures`、`transform_into_after_play`、`attack_command_id`、三个 `*_OFFER` 临时标志等）是读码推断，没有逐个构造中途状态验证；有 pending 时它们可能非零，但 pending 本身已经丢了。
- 能力柄 `PowerInst.handle` 导入时按生物、能力顺序从 1 重编。本批场景里 A 与 B 的能力柄相同（实测）；它只作身份用于钩子监听，读码判断不影响结算，但会进打包编码。

## 复现

```bash
sh target/fidelity-driver/run.sh
```

驱动源码 `target/fidelity-driver/src/main.rs`（独立 crate，自带空 `[workspace]`，目标目录 `target/fidelity-driver/target`）；场景建局用 `git show HEAD:sts2-cli/src/scenario.rs` 取的副本。单独跑：

```bash
D=target/fidelity-driver/target/release/fidelity-driver
$D <场景.json> <输出目录>                       # A/B/C 的 Debug、两次导出 JSON、搜索对照
$D <场景.json> <输出目录> ctx_act cards+caches  # B 的字段组换回 A 的值；rev: 前缀为反方向
$D <场景.json> <输出目录> pack                  # A 与去掉空扩展的 A 的打包结果对比
$D <场景.json> <输出目录> walk 2000             # 逐步往返
```

实验数据在 `target/fidelity-driver/out/`：`baseline.txt`、`baseline-pending.txt`、`bisect.txt`、`walk-all.txt`，以及各根目录下的 `A/B/C.debug.txt`、`export1/2.json`。

---

## 附录：字段清点

计数规则：按叶子字段计（`PlayerCounters` 26 个计数器逐个计；`player`、`cards`、`creatures`、`semantic_history`、`static_ctx` 这类容器不单独计）。合计 **248 个：保真 175、重算 41、丢失 23、改变 9**。

「结算」「搜索」两栏只对非保真项填写。

### BattleState（不含容器，38 个）

| 字段 | 类别 | 说明 / 读者 | 结算 | 搜索 |
|---|---|---|---|---|
| `current_side` `round_number` `is_player_extra_turn` `gold_was_stolen` `battleworn_dummy_timed_out` `next_creature_id` `run_rngs` `player_rngs` `ally_handles` `enemy_handles` `escaped_handles` `removed_handles` `spawned_enemy_handles` `pet_handles` `damage_history` | 保真（15） | RNG 含计数器（`RngWords`）；`ValueProp` 按已定义位截断 | | |
| `initial_encounter_monster_count` | 保真 | 为 0 时导入改用 `enemy_handles.len()`（`snapshot.rs:1481`）；Rust 自身导出总是非 0 | | |
| `is_in_progress` | 重算 | 导入固定 `true` | 无 | 无 |
| `next_creature_handle` | 重算 | 最大柄 + 1；生物不过滤，一般能还原 | 无 | 无 |
| `next_power_handle` | 重算 | 与能力柄重编号一起算 | 无 | 进打包（`packer.rs:2613`） |
| `hook_cache` `deck_dirty` `relic_dirty_mask` `handle_layout` `card_meta_dirty` `extra_clutter_hint` `eot_card_cleanup_dirty` | 重算（7） | 缓存 / 脏标记，导入或搜索入口（`coordinator.rs:9176–9282`）重建。实测与 A 不同（如 `deck_dirty` A=true、B=false），单独换回不改节点数 | 无 | 无（实测） |
| `next_card_handle` | **改变** | 最大现存柄 + 1（`snapshot.rs:1486`），`removed_from_state` 的牌被过滤后会变小。读者 `commands/card_pile.rs:314`、`commands/card.rs:233`、`engine.rs:66` 分配新柄 | **是**（实测 o045，回放的柄号指向别的牌） | 是 |
| `card_extensions` | **改变** | 空扩展丢弃、其余重编号（`snapshot.rs:1017–1026`）。读者见正文 ① | 否（读码） | **是**（实测） |
| `power_extensions` | **改变** | 只为 `ImpaledPower` 或有私有字段的能力分配（`snapshot.rs:1208`），重编号；空扩展丢弃 | 否（读码） | 是（`packer.rs:3093` 写 `ext_index.is_some()`） |
| `pending` | **丢失** | 见现象 2 | **是**（实测） | 是 |
| `next_attack_id` | 丢失（→1） | `commands/damage.rs:101`；只作一次攻击的身份，与 `attack_command_id` 比较 | 动作边界无（读码） | 无 |
| `is_starting` `won` `end_player_turn_requested` `card_action_boundary_depth` `vakuu_auto_select_depth` `attacking_creatures` `deferred_death_cleanup` | 丢失（7） | 只在开战 / 结算 / 动作中途非零（`hooks.rs:476`、`engine.rs:2372`、`state.rs:5596/5612/5645`）。`won` 由 `step` 响应另给 | 动作边界无（读码） | `card_action_boundary_depth` 进打包 |

### PlayerInst（28 个）

| 字段 | 类别 | 说明 | 结算 | 搜索 |
|---|---|---|---|---|
| `current_hp` `max_hp` `block` `cumulative_hp_lost` `gold` `max_energy` `base_orb_slot_count` `is_active_for_hooks` `can_use_or_remove_potions` `energy` `stars` `phase` `turn_number` `hand` `draw` `discard` `exhaust` `play` `deck` `potion_slots` `orb_capacity` `orbs` `arrows` `relics` | 保真（24） | `effective_max_energy` 只出现在 `step` 响应，导入忽略 | | |
| `counters`（26 个计数器） | 保真（按 1 项计入此表，合计里按 26 计） | serde 直通 | | |
| `creature_handle` | 重算 | 取 `is_player` 的生物 | 无 | 无 |
| `combat_generated_potion_mask` | 丢失（→0） | `coordinator.rs:4505`、`por.rs:370`：战斗中生成的药水免费；丢失后按付费计价 | 无 | **是** |
| `card_or_potion_effect_depth` | 丢失（→0） | `engine.rs:990/1220`，出牌 / 用药中途才非零 | 动作边界无 | 无 |

### CardInst（23 个）

| 字段 | 类别 | 说明 | 结算 | 搜索 |
|---|---|---|---|---|
| `handle` `id` `upgrade_level` `deck_card_handle` `clone_of_handle` `local_keywords` `keywords_added_from_outside` `keywords_removed_from_outside` `canonical_base_energy_cost` `base_energy_cost` `floor_added_to_deck` `captured_energy_x_value` `base_replay_count` 4 个 `temp_*cost_override*` `affliction` | 保真（18） | 关键词 7 位全覆盖；数值按 i16 截断 | | |
| `pile` | 重算 | 由各牌堆柄列表反推，不在任何堆为 `None` | 无 | 无 |
| `ext_index` | **改变** | 空扩展 → `None` | 否 | **是**（实测） |
| `temp_flags` | 改变 | 11 位里 8 位往返；`POTION_OFFER` `DISCOVERY_OFFER` `SPLASH_OFFER` 不导出 | 只在选择进行中非零（读码） | 无 |
| `removed_from_state` | **改变** | 为真的牌导出时整张过滤（`snapshot.rs:1564`） | **是**（经 `next_card_handle`，实测） | 是 |
| `transform_into_after_play` | 丢失 | `engine.rs:988/1080`，出牌中途才有值 | 动作边界无 | 无 |

`CardExtension`（3）、`EnchantmentInst`（4）、`AfflictionInst`（2）、`LocalEnergyModifier`（3）共 12 个：保真。附魔状态未知字符串导入为 `Normal`。私有字段里的 `CardHandle` 在 Rust 自身往返中保真；上游抓取写空柄时导入成 0 的问题见 `KNOWN-ISSUES.md` 护臂条目。

### CreatureInst / MonsterInst / PowerInst / PowerExtension

| 字段 | 类别 | 说明 | 结算 | 搜索 |
|---|---|---|---|---|
| Creature：`handle` `current_hp` `max_hp` `block` `cumulative_hp_lost` `side` `is_player` `is_detached` `monster_id` `combat_id` `pet_owner_player_index` `slot_name` | 保真（12） | | | |
| Creature：`has_minion_power` | 重算 | 由能力列表推导，总能还原 | 无 | 无 |
| Monster：`rng` `is_performing_move` `spawned_this_turn` `current_state_id` `next_move_id` `next_move_can_transition_away` `performed_first_move` `state_log_ids` `transient_move_follow_up_state_id` `setup_fields` `private_fields` | 保真（11） | | | |
| Monster：`monster_id` | 重算 | 取生物的 `monsterId` | 无 | 无 |
| Power：`id` `amount` `amount_on_turn_start` `skip_next_duration_tick` `applier_handle` | 保真（5） | | | |
| Power：`handle` | 改变 | 按生物、能力顺序从 1 重编；只作钩子身份（`hooks.rs:831–913`） | 否（读码） | 进打包 |
| Power：`ext_index` | 改变 | 重编号 / 空扩展丢弃 | 否 | 是 |
| PowerExt：`private_fields` `hit_counter` `impaled_arrows` | 保真（3） | 后两项经 `ImpaledPower._hitCounter/_arrowSources` 私有字段往返 | | |
| PowerExt：`attack_command_id` `amount_when_attack_started` | 丢失（2） | `powers/batch_a_m.rs:996–1027`、`batch_n_z.rs:3736–3762`，一次攻击进行中才有值 | 动作边界无（读码） | 无 |

`RelicInst`（6）、`OrbInst`（3）、`ArrowSlotInst`（1）、`DamageHistoryEntry`（15）：保真。`ArrowSlotDto.destroyAfterImpaled` 不导出，导入也不读，内核无对应字段。

### SemanticHistory（12 个）

| 字段 | 类别 | 说明 | 结算 | 搜索 |
|---|---|---|---|---|
| `exhausts` `card_block_gains` `orb_channels` `energy_spent` `card_drawn` `actor_events` | 保真（6） | | | |
| `turn_cache` | 重算 | `refresh_turn_cache`（`snapshot.rs:1522`） | 无 | 无 |
| `prior_player_unblocked_hits` `prior_player_damaged_turn` `prior_exhaust_count` | 丢失（3） | 由 `compact_prior_turn_history`（`state.rs:5996`）把往回合历史折叠而来；读者 `cards/ironclad.rs:306`（受击次数）、`relics/batch_a_m.rs:2063`（情感芯片 EmotionChip）、`cards/ironclad.rs:1628`（Midnight）。只有 `compact_turn_history = true`（搜索内部）才折叠，现有导出路径拿不到折叠过的状态 | 理论上是，现路径不触发（读码） | 进打包 |
| `growth_rewards` `brightest_flame_max_hp_spent` | 丢失（2） | 搜索内的收益记账；后者由宿主以 `initialBrightestFlameMaxHpSpent` 经策略传入 | 无 | 是 |

### RootStaticContext（47 个）

| 字段 | 类别 | 说明 | 结算 | 搜索 |
|---|---|---|---|---|
| `encounter_id` `room_type` `encounter_slots` `game_mode` `ascension` `character_id` `dominion_id` `has_murderous_modifier` `run_model_ids` `card_generation_pools` `colorless_card_pool` `curse_card_pool` `other_character_card_pool` `tarot_card_pool` `potion_generation_pool` `total_floor` | 保真（16） | Rust 往返保真；上游 C# 抓取不带，需宿主并入（现象 3）。`game_mode` 的 `Daily` 导入为 `Standard` | | |
| `encounter_is_weak` | 改变 | 导入取 `dto 值 || ID 以 _WEAK 结尾`；场景建局写死 false，故 4 个 `_WEAK` 根实测变 true | Blitz 才有 | Blitz 才有（`eval.rs:610`） |
| `act_index` | **丢失（→0）** | 正文 ② | **是**（`creature.rs:644–648`，实测） | **是**（Boss 房，实测） |
| `map_col` `map_row` | **丢失（→0）** | 同一种子公式 | **是**（读码；场景本身为 0，所以本批实验看不到） | 无 |
| `transformation_pools` | 丢失（→空） | `commands/card_factory.rs:179/273` 变化牌池；目前没有任何入口设置它，场景与宿主都为空 | 现路径无 | 无 |
| `root_run_rng_string_seed` `root_deck_prefix_len` `root_deck_cards` `root_deck_handles` `root_deck_contiguous` `root_card_floors` `has_root_relics` `root_relics` `root_relic_headers` `compact_turn_history` `has_root_rngs` `root_run_rngs` `root_player_rngs` `root_run_rng_counters` `root_player_rng_counters` `has_root_clutter_indices` `root_initial_cards_len` `root_combat_clutter_indices` `root_all_clutter_indices` `root_initial_cards` `root_card_fast_hash` `root_combat_delta_len` `root_clean_eot_mask` `has_root_card_hook_mask` `root_initial_card_hook_mask` `pool_cache` | 重算（26） | 导入（`snapshot.rs:1308–1375`）或搜索入口重建；A 与 B 的值大量不同（如前缀长度 0 对 31），但都是对同一状态的缓存；单独换回不改节点数（实测 `ctx_roots`）。唯一例外是它们由 `cards` 推导，所以继承了空扩展的差异 | 无 | 无（自身） |
