# 社区对局包能否在 v0.114.0 上忠实恢复：可行性探查（2026-11-30）

对象：上游离线宿主 `OfflineSearchHarness`（`upstream/CombatSolver`，提交 b3398d8e，1.0.6，用现成构建产物，没有重建）的 `--replay-bundle`；本机游戏 v0.114.0；对局包录自 v0.111.0（求解器 0.46–0.49）。源码一处没改，上游被跟踪文件 `git status` 为空。下文除标「推断」的地方外都是实测。

## 结论：部分可行

5 个包在 v0.114.0 的真游戏逻辑上**都能恢复到第 1 回合可操作**，并且能求解、能部署、能抓出 Rust 根状态。和包里记录的第 1 回合状态逐字段比：生命、格挡、能量、金币、敌人（ID、站位、生命、意图）、怪物 AI 状态、能力、药水、遗物计数、弃牌堆和消耗堆，以及除洗牌以外的全部随机数流都对得上；**只有手牌和抽牌堆的顺序、以及洗牌随机数流对不上**。原因是两个版本洗牌消耗随机数的方式不同（见第 3 节）。所以现在得到的是「同一局面、但牌序不同」，还不是逐位恢复。录制的操作也回放不了：模型 ID 哈希不一致时宿主直接拒绝。

## 1. `--replay-bundle` 的流程（读码）

入口在 `Program.cs:48` → `PlayerBeatReplayRunner.RunReplayBundle`（`PlayerBeatReplayRunner.cs:517`）。

1. **读包** `LoadBundle`（:1181）
   - 可以传目录，也可以传 zip。传 zip 时会解到 `Path.GetTempPath()/combatsolver-replay-<guid>`（:1192），结束后删除。本次全部传已解压的目录，没有产生临时目录（运行前后实测 `$TMPDIR` 里都是 0 个）。
   - 读 `replay/checkpoint.json`，要求 `schemaVersion == 2`（:1226），并要求 `recording.complete == true`（:1232）。
   - 读 `recording/origin.json`、`origin.save`、`events.jsonl`（检查序号连续）、各检查点的 metadata（其中的 `exactContinuationState` 就是续用戳）、`report.json`。
   - 真值取自 `checkpoint.json` 的 `searchResults` 时间线（`ExtractGroundTruth`，:3139）。
   - `ModelHashMatches = origin.modelIdHash == ModelIdSerializationCache.Hash`（:1295）。
2. **恢复** `RestoreBundleToTurn1Playable`（:1328）。走的是「从存档重建整局再进战斗」：
   - `origin.save` 直接用 `JsonSerializer` 反序列化成 `SerializableRun`，**不走存档迁移**（:1337）；只支持单人（:1341）。
   - 依次调用 `RunState.FromSerializable`、`SetUpSavedSingleplayer`、`ShouldSave=false`、`GenerateMap`，再把 action/hook/choice/reward 编号快进到 origin 记录的值。
   - `EnterRoomDebug(遭遇)` 进入战斗，由真游戏自己完成开战与第 1 回合抽牌（:1401）。开战时如果要选牌，用 `events.jsonl` 里录到的选择回填（:1393）。
   - 开战钩子里用 `combat_start` 检查点的 run-state 覆盖三条跑局随机数流 `up_front`、`unknown_map_point`、`treasure_room_relics`（:1374、:3990）。玩家的洗牌流不覆盖。
3. **对账**：开战时和第 1 回合可操作时，各拿当前的 `ContinuationStamp` 和包里录的戳整串比较（:1376、:1409）。原生二进制状态只在哈希一致时才比（:1384、:1418）。
4. **之后**
   - 不带参数：在恢复出的根上求解一次（`SolveRestoredRoot`，:1695），打印「旧求解器 / 玩家实录 / 当前求解器」对照表。
   - `--deploy`（:1738）：在内存里的真游戏逻辑上逐回合按求解器路线出牌，路线与实际状态不符就重新求解，统计实际战损。这里的「部署」不是往游戏目录拷文件。
   - `--lockstep-actions`（:1440）：按 `events.jsonl` 解码录到的操作，在真游戏和 HotKernel 上同步执行，并和后续检查点对账。
   - `--dump-diff`：把以上结果写成 JSON。

**版本与环境校验**：

- 游戏版本、模组环境都**不校验**，只打印出来。
- 哈希不一致时：恢复与求解照常进行，只跳过原生状态比较；`--lockstep-actions` 则**直接拒绝**（:1450-1455，报错「modelIdHash 不一致…无法用原版 sts2.dll 解码 events.jsonl 原生事件」）。
- 没有任何迁移逻辑。上游文档 `docs/CHECKPOINT_REPLAY.md:41` 说的「哈希不同只作诊断、按续用戳全字段对账」是游戏内无人测试那条路，不是离线宿主这条。

## 2. 安全结论

读码：

- 存档层是纯内存的 `MemorySaveStore` 加 `SaveManager.MockInstanceForTesting`（`GameBootstrap.cs:343-361`）。
- `ProgressSaveManager.SaveProgress`、`RunManager.WriteReplay` 被跳过（:298-309）。
- Godot 的 `FileAccess`、`DirAccess` 返回 null。
- `TestMode.IsOn=true`（:334），重建出的 `RunManager.ShouldSave=false`。
- 联网相关：
  - `CombatBugReportUploader` 只在设置面板和游戏内无人测试里调用。
  - `OnlinePresence.Start` 需要 `SolverDispatcher` 和 NGame，宿主不构造这两样。
  - Sentry 自己打印「not loaded… skipping」。
- 宿主唯一的落盘是模组日志 `<repoRoot>/.local/offline-harness/replay-bundle-logs/logs/<pid>-<guid>/process.jsonl`（:4147，repoRoot 由程序位置推出，即上游副本；该目录被上游 `.gitignore` 忽略）。本次产生的 11 个日志已移到 `target/restore-probe/harness-logs-moved/`，上游 `.local/offline-harness/` 恢复为只有原来的 `hot-parity/`。

实测：一共运行 16 次（11 次宿主、5 次探针）。每次运行前都用 `pgrep` 确认没有游戏进程，前后各对 `~/Library/Application Support/{SlayTheSpire2,CombatSolver,Sentry}/` 记一份清单（mtime、大小、路径），每份 4980 个文件，**16 次全部没有差异**。快照在 `target/restore-probe/runs/*/snap-{before,after,diff}.txt`。没有部署模组，没有启动游戏，没有下载任何东西。

## 3. 试跑结果

选包方法：先在内存里扫完全部批次包，结果在 `target/restore-probe/scan.json`。其中 4 个包除 RitsuLib 外没有任何第三方程序集；另选 1 个带很多模组的包作对照（其中有角色模组 Watcher）。包解压在 `target/restore-probe/bundles/<批次>-<条目>/`。

所有包的哈希都和本机不一致（本机 v0.114.0 为 `3397020519`）。

- **哈希来源（推断）**：70 个内层包里有 55 个的哈希都是 `1568834832`，推断这是 v0.111.0 原版的模型表。其余 5 种值来自内容模组。所以即使是干净的包，哈希也对不上，主因是游戏版本，不是模组环境。
- **耗时与退出码**：不带参数、`--deploy` 两种方式都是 5/5 退出码 0，每次 2.6–6.5 s。恢复本身 0.3–0.5 s。

| 包 | 角色 vs 遭遇 | 第三方模组 | 恢复 | 宿主对账 | 第 1 回合状态逐字段比（探针） | 当前求解：根 / 部署 | 包里记录：原预测 → 更优 |
|---|---|---|---|---|---|---|---|
| Q003-O009 | 铁甲 vs `DECIMILLIPEDE_ELITE` A6 | 无 | 成功 | DIFF：戳格式不同（`pets=`） | 只有 H、D、R 洗牌流不同（录制 528 / 恢复 507；存档 506，牌组 23） | 胜 40 / 胜 34 | 91 → 74 |
| Q009-O039 | 静默 vs `EXOSKELETONS_NORMAL` A3 | 无 | 成功 | DIFF：开战时格挡 0 / 10（时点差） | H、D、R 洗牌流（360 / 344；存档 343，牌组 18）；遗物计数只是格式差 | 胜 0 / 胜 0 | 5 → 0 |
| Q011-O050 | 亡灵 vs `PHROG_PARASITE_ELITE` A10 | 无 | 成功 | DIFF：开战时 osty 编号（时点差） | H、D、R 洗牌流（59 / 46；存档 45，牌组 15） | 胜 34 / 胜 34 | 40 → 31 |
| Q006-O024 | 储君 vs `INKLETS_NORMAL` A9 | 无 | 成功 | DIFF：戳格式不同 | H、D、R 洗牌流（67 / 60；存档 59，牌组 9） | 胜 15 / 胜 15 | 15 → 7 |
| Q012-O053 | 静默 vs `VANTOM_BOSS` A10 | 14 个，含 Watcher | 成功 | DIFF：戳格式不同 | H、D、R 洗牌流（259 / 244；存档 243，牌组 17），另有 `energy_costs` 流 4 / 5 | 胜 28（用 1 瓶）/ 同 | 37 → 11（用 2 瓶） |

另外对 Q003-O009 跑了一次 `--lockstep-actions`：退出码 1，0 步回放，报错原文：

> modelIdHash 不一致（bundle=1568834832, current=3397020519）

**宿主自己的对账不可用**：5 个包全部报 `start_stamp=DIFF`。1.0.6 的戳比 0.4x 多 9 个字段（`pets`、`melodies`、`showOff`、`arrows`、`impaled`、`fool_powers`、`non_combat_generation`、`max_hand_size`、`combat_rules`），单张牌的写法也多了几段。宿主只报整串比较的第一处差异，跨求解器版本必然是 DIFF，看不出真实差别。

**所以另写了探针**：`target/restore-probe/probe/`，约 90 行。它用反射调用现成宿主 DLL 里同一套 `LoadBundle` 和 `RestoreBundleToTurn1Playable`，抓下当前的戳，以及 `InCombatLiveStateCapturer.Capture`、`CaptureHostMetadata` 的结果。然后按字段名和包里第 1 回合检查点（`search_request_AutoTurnStart`，游标 0）的戳比较。每个包有 24–33 个共有字段。结果：

- 共有字段里，除 `H`（手牌）、`D`（抽牌堆）、`R`（随机数）外全部逐字相同。
- 手牌加抽牌堆的牌名多重集合在 4 个包里相同。O009 不同，原因是只有手里的牌被升级了（这是抽到哪几张造成的连带差异）。
- 洗牌流的规律 5 个包完全一致：v0.111.0 从存档计数到开战消耗了「牌组张数 − 1」次（22、17、14、8、16），v0.114.0 只消耗 1 次。**推断**：v0.114.0 改了洗牌实现（没有反编译核对）。这是版本差造成的根本障碍：只用 v0.114.0 的逻辑从开战前存档往下跑，永远洗不出原局的牌序。
- O053 的 `energy_costs` 流差 1 次，**推断**是抽到的牌不同造成的连带差异。
- 时点差：开战那一刻的格挡、osty 编号不同，到第 1 回合可操作时已经一致。
- 5 个包的根状态都抓到了，即 `runs/p-*/probe/live-state.json` 和 `host-metadata.json`。这些文件**没有**喂给我们的内核试导入。

**战损不可直接比**：「原预测 → 更优」是 0.4x 求解器在 v0.111.0 上的预测值；其中 O009、O024 的「更优」是玩家手动打完第 1 回合后重新预测的。当前的数字来自 1.0.6 求解器、v0.114.0 数值，牌序也不同。表里只照录，不下好坏结论。

## 4. 绕行办法（只描述，未实现）

1. **牌序与洗牌流**：恢复到第 1 回合后，按 `replay-state/000001-*.json` 的 `players[].piles`（各牌堆有序，带 `serialized` 和 `fields`）重排手牌和抽牌堆，再用 `run-state/000001-*.save` 的 `rng.rngs.shuffle` 覆盖洗牌流。游戏内无人测试已经有这套逻辑，`UnattendedTestRunner.ReplayState.cs:713` 的 `RestoreReplayPilesAsync` 就是一例，但它和界面节点耦合，要去掉界面部分后移植。之后用「按字段名、忽略新增字段、规范化牌写法」的方式重新对账。**推断**：这样第 1 回合状态可以全字段一致，但以后再洗牌时仍按 v0.114.0 规则，和原局不同。
2. **录制操作**：原生事件解不了码。`events.jsonl` 每行的 `Description` 是可读文本，形如 `PlayCardAction card: CARD.X (...) index: N targetid: M`、`Choice 0: CombatCard; indexes=...`、`EndPlayerTurnAction`，可以靠解析文本重建操作。`index` 像是战斗内的牌编号，不是手牌下标，含义没有核实。另一条路是取得 v0.111.0 的模型 ID 表做映射，本机没有 v0.111.0。
3. **数值版本差**无法绕过。即使状态逐位一致，0.4x 的预测战损也只能当参考，不能当标准答案。

## 5. 接入 `tools/lockstep-host` 的方案（只写不做）

- 新增一个模式 `--restore-bundle <dir> --export-roots DIR`：
  1. 恢复：照抄或反射调用 `LoadBundle`、`RestoreBundleToTurn1Playable`。它们是上游的 private 方法，按 lockstep-host 的惯例逐字复制并标「复制自上游」，约 150 行。
  2. 第 4 节第 1 条的牌堆与洗牌流覆盖，加上分字段对账，约 150–250 行。
  3. 抓取与导出：复用现有 `--export-roots` 的写法，即 `RustLockstepFuzzer.cs:522-524` 的 `Capture` 加 `CaptureHostMetadata` 并入。探针已经证明这一步在恢复出的战斗上能跑通。
  4. 每个包输出根状态和对账报告。
- 合计约 300–500 行，不改上游。
- 包里「更优路线」的机器可读程度：
  - `static-evidence.json` 至少有三种写法：
    - `searchComparison.before/after.plannedActions`：结构化，有 `kind`、`turn`、`cardId`、`cardOccurrence`、`targetCombatId`、`choice`、`potionSlot`。
    - `originalResult/currentResult.actions`：只有牌 ID 字符串，信息不全。
    - `originalResults/improvedResults`：O039 的写法，本次没有细看。
  - `checkpoint.json` 的 `searchResults[].plannedActions` 是结构化的，宿主就用它取真值。
  - `diagnostics/current-route.txt` 和 `last-route.txt` 是日志文本（`ACTION`、`FORECAST`、`TURN_OUTCOME`、`RESULT` 行）。
  - `recordedManualActions` 和 `events.jsonl` 是玩家实际操作。
- 求解器的多回合计划依赖原局的抽牌顺序。**推断**：只有当前回合的动作能映射成我们内核的动作序列（按牌 ID 加出现次序，目标用 `combatId` 查柄）；后续回合的动作要先完成第 4 节第 1 条，即使完成了，再洗牌之后仍会偏离。

## 6. 没做的与最不确定的

- 抓到的 `live-state.json` 没有喂给 `sts2 step` / `sts2 solve`（按约束不碰 `target/release`）。能不能导入没有验证。
- 洗牌实现改动只从计数规律推断，没有反编译两版核对。
- 只试了 5 个包。包里如果有模组新增的模型（牌、遗物），`FromSerializable` 大概率会失败，这一点没有测：O053 的存档里只有原版模型。
- 探针只比了续用戳覆盖的字段。附魔、遗物私有字段等如果不在戳里，就没有逐项核对。
