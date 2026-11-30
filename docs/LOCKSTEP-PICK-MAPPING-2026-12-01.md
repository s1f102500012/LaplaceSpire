# 锁步对拍器：选牌按身份映射（2026-12-01）

接 `docs/LOCKSTEP-COVERAGE-2026-11-30.md`（第 3、4、6 节）与 `docs/FORK-FIXES-ROUND4-2026-11-30.md`。第四轮内核修复后重跑 5 批 500 场，剩下的 14 次实质发散全是 H1 类（同 ID 同升级多副本时选到不同副本）。这一轮只改对拍器（`tools/lockstep-host/`），**没有改内核五个包、`sts2-cli`、上游副本**。
标注约定同前：「实测」是本轮运行的输出；「读码」是读两边源码确认的；「推断」是没有验证的判断。

## 结论

- **H1 类 14 → 0（实测）**。第四轮那 5 批（high-risk 4026 的 200 场、sweep 7002 的 200 场、sweep 7001 前 100 场）重跑后实质发散 14 → 1；剩下的 1 次是新露出的内核错（见第 3 节）。
- **选牌映射失败 0 次，「Rust 多问的窗口」0 次**（8 批 758 场合计，实测）。
- **「HotKernel 选牌已用完」4 类全部是对拍器口径问题**，不是内核多问 / 少问选择：千场里出这条的 12 步，重跑覆盖到 7 步（第四轮 5 批里 3 步、sweep 4026 两批里 4 步），现在全部比较成功、实质层 0 差异；另 5 步在没重跑的 `cov-all-7003`、`cov-sweep-7001-b`。见第 2 节。
- **Unleash「不可打出」跳过消失**（`hr-4026-a f46 s20` 现在比较成功、实质层 0 差异），证实是 H1 连带出错（第四轮的判断）。
- **新露出 1 类实质发散**：洗牌时多张「完美契合」PerfectFit 置顶次序，Rust 内核错（读码 + 实测），已记入 `docs/KNOWN-ISSUES.md`「未修复」。
- 运行约束：8 批都经 `run.sh`，存档目录（4921 项）、mods 目录（503 项）、CombatSolver/Sentry 目录（74 项）前后清单全部无差异；每批前 `pgrep -x SlayTheSpire2` 无游戏进程；串行、宿主 RSS 峰值 207–245 MB。

## 1. 改法

代码：`tools/lockstep-host/PickMapping.cs`（新）、`RustLockstepFuzzer.cs`。提交 `b2fa115`。

### 1.1 用真游戏实际选中的牌，而不是 HotKernel 的记录

旧办法在真游戏执行之前调 Rust，只能用 HotKernel 的选牌记录（牌 ID、升级、按 HotKernel 完整状态键计的同键次序）去 Rust 候选里按「ID+升级」数第几张——两边计次的口径不同，同名多副本时选到另一张。

新办法把一步的顺序改为：抓 S_k →（建好 Rust 动作）→ **真游戏执行** → 调 Rust → 抓 S_{k+1} 比较。Rust 只读 S_k / 连走状态，真游戏执行不影响它的输入。真游戏的选法不变（仍是上游 `LockstepCardSelector` 按 HotKernel 选牌喂回），外面包一层 `RecordingCardSelector`，每次选牌记下：

- 窗口的最少 / 最多选数、候选数；
- 每张选中的牌在**选牌那一刻**的所在牌堆（hand/draw/discard/exhaust/play，或 none = 不在战斗牌堆的生成候选）、位置、身份键、在该堆同键牌里的名次（生成候选记候选列表下标）。

主线的动作序列与之前完全相同（8 批的总步数与第四轮 / 千场时逐批相等，见第 2 节表）。

### 1.2 身份键

`牌 ID | 升级 | 当前实际费用 | 附魔（ID:层数:状态）| 苦痛（ID:层数）| 有效关键词 | 下次打出消耗 | 重放次数 | 本回合保留 | 本回合奇巧`，另要求所在牌堆相同。

- 实际费用：真游戏侧 `GetWithModifiers(All)` / `GetStarCostWithModifiers()`，Rust 侧取 step-host 响应的 `derived.costs`（NeedsChoice 响应里也有，实测）；格式与实质层费用比较相同（`E1/S-1`）。用实际费用而不用 `localEnergyModifiers` 等表示字段，因为后者属于记账层，两边写法本来就不同。
- 有效关键词 = 本地 ∪ 外加 − 外减。两边「外加关键词」写法不同（F 类记账差异），取有效集合后可比。
- 不放进键的：牌柄、`deckCardHandle` / `cloneOfHandle`、`floorAddedToDeck`、私有字段（都是记账层或两边天生不同）。

### 1.3 匹配规则

- Rust 每回一次 NeedsChoice，取真游戏下一个窗口，逐张在候选里找「同堆、同键」的牌：
  - 多张同键：取同键名次与真游戏那张相同的；名次对不上就取第一张。键相同即可观察状态全同，任选其一安全。
  - 生成候选：同键里优先候选下标相同的。
- **任何一张找不到 → 跳过本步，原因「选牌映射失败:…」**，计数 `pick_map_fail`（按类别 + 来源），前 200 条明细 `pick_map_fail_detail`，每类最多存 3 个包到 `repro/pick/`（请求、NeedsChoice 响应、真游戏窗口）。不退回旧的按次序办法。
- 选出张数不在 Rust 窗口的 [min, max] 内：同样记映射失败。
- Rust 窗口候选数 ≤ 最少选数：原版 `CardSelectCmd` 此时自动全选、不调选择器，真游戏没有记录；照原版全选，不消耗真游戏窗口（`pick_note`）。
- 真游戏的强制窗口（候选 ≤ 最少选数，只因要求手动确认才调了选择器）若 Rust 没问：跳过这个真游戏窗口再试下一个（`pick_note`）。
- 真游戏已没有窗口而 Rust 还在问（非强制）：跳过，原因「选牌未支持:真游戏没有对应的选择窗口」，计数 `pick_extra_rust_windows`。
- Rust 走完而真游戏还有非强制窗口没用掉：照常比较，只计 `pick_note`（这一轮 0 次）。

### 1.4 出牌映射

原来只核对同位置的牌 ID、升级。附魔、苦痛、关键词属于未分层字段，不触发重新对齐，所以两张同名副本的这些属性互换后连走仍继续，之后按位置出牌会打出另一张（Unleash 一例）。现在同位置还要求身份键（不含费用；费用逐位置已由实质层比较保证）相同，不同就按「连走已发散」处理：记一次「映射」发散并用 S_k 重新对齐，不改用别的位置。

## 2. 重跑结果（实测）

`tools/lockstep-host/cov_batches.sh target/coverage/batches-pm.txt`，`--anchor fight --max-turns 30`，`sts2` 为工作副本 `target/release/sts2`（第四轮内核）。

| 批次（新） | 对照 | 步 | 比较（新 / 旧） | 跳过（新 / 旧） | 实质发散（新 / 旧） | 选牌步映射成功（新 / 旧） |
|---|---|---|---|---|---|---|
| pm-hr-4026-a | r4-hr-4026-a | 3011 | 2909 / 2907 | 2 / 4 | **0** / 2 | 216 / 215 |
| pm-hr-4026-b | r4-hr-4026-b | 2263 | 2159 / 2159 | 5 / 5 | **1** / 9 | 213 / 213 |
| pm-sweep-7002-a | r4-sweep-7002-a | 2551 | 2453 / 2451 | 0 / 2 | **0** / 1 | 141 / 139 |
| pm-sweep-7002-b | r4-sweep-7002-b | 2609 | 2509 / 2509 | 0 / 0 | 0 / 0 | 127 / 127 |
| pm-sweep-7001-a | r4-sweep-7001-a | 2651 | 2552 / 2552 | 0 / 0 | **0** / 2 | 119 / 119 |
| **第四轮 5 批合计** | | 13085 | 12582 / 12578 | 7 / 11 | **1 / 14** | 816 / 813 |
| pm-syn-4026 | cov-syn-4026（千场，修复前内核） | 1154 | 1095 / 1095 | 2 / 2 | 0 / 16 | 64 / 64 |
| pm-sweep-4026-a | cov-sweep-4026-a（同上） | 2562 | 2462 / 2461 | 0 / 1 | 0 / 9 | 121 / 120 |
| pm-sweep-4026-b | cov-sweep-4026-b（同上） | 2548 | 2448 / 2445 | 0 / 3 | 0 / 9 | 107 / 104 |

- synergy 与 sweep 4026 两批的「旧」是千场时修复前内核的结果，其中的发散是 K1/K2/K3/K4/K5 等已在第四轮修掉的内核错，不能和新数字直接相减，只说明新跑没有剩下发散。sweep 4026 两批是为「选牌已用完」里的 NeowsFury、Guards 补跑的。
- 新的跳过全部是抓取器不支持的星费表示（NotYet 2、Slimed 5）与 FatGremlin 怪物状态（2），与之前相同。
- 选牌映射失败 0、Rust 多问的窗口 0、`pick_note` 0（没有出现强制窗口两边不一致的情形）。
- 有发散的场 1/758；胜负不一致 0；提前结束 4 场（3 场 C# 状态戳不一致、1 场开局即结束，与对照批相同）。

### 原来 14 次 H1 所在的步（实测，抽查）

`hr-4026-a f43 s60`（DaggerThrow）、`f65 s2`（LockedIn）、`sweep-7002-a f29 s25`（Charge）都比较成功、实质层 0 差异。以 DaggerThrow 为例：手里两张 Survivor，一张带 Hexed 苦痛、一张带 Adroit 附魔，旧办法选到了另一张；新键里苦痛 / 附魔不同，直接对上。

### 「HotKernel 选牌已用完」4 类

原条件是：Rust 窗口 `minCount = 0`、`canSkip = false`、HotKernel 选牌已用完、这一窗口一张没选——旧代码在这种情况下拒绝交空选择。读码：这 5 个实体在 Rust 里都是一个「选任意张」窗口（`select_cards(..., 0, N, ...)`：Ashwater、GamblersBrew 0..∞ 张手牌，Purity、NeowsFury 0..N 张），HotKernel 这一步记的唯一一条选牌是「不选」（`HotChoiceKind.None`），真游戏同样选了 0 张。空选择本来就合法，`canSkip` 只是 Rust 的另一个标志。新办法按真游戏的窗口（0 张）交空选择即可。

| 实体 | 原来出现的步 | 新结果（实测） | 结论 |
|---|---|---|---|
| Ashwater | sweep-7002-a f29 s5、sweep-4026-b f111 s1（另 2 次在 cov-all-7003，没重跑） | 比较成功，实质层 0 差异 | 对拍器口径问题，已修 |
| NeowsFury | sweep-4026-a f30 s4、sweep-4026-b f114 s18 | 同上 | 同上 |
| Guards | sweep-4026-b f187 s15 | 同上 | 同上 |
| Purity | sweep-7002-a f42 s3 | 同上 | 同上 |
| GamblersBrew | hr-4026-a f52 s3（另 3 次在 cov-all-7003 / cov-sweep-7001-b，没重跑） | 同上 | 同上；第四轮修的内核错（先打奇巧牌再抽）是另一回事 |

没有发现内核多问或少问选择的情形，所以这一项没有新增已知问题。cov-all-7003、cov-sweep-7001-b 里的 4 次没有重跑，结论按同一条件推断。

## 3. 映射修好后露出的问题

### 3.1 实质发散：洗牌时多张 PerfectFit 的置顶次序（Rust 内核错，新记入已知问题）

- 现象（`pm-hr-4026-b f147`，实测）：弃牌堆里两张带「完美契合」PerfectFit 的 SolarStrike，一张是复制出来的、外加了 Ethereal。第 11 步回合结束洗牌后，真游戏抽到带 Ethereal 的那张，Rust 抽到另一张。两张 ID、升级、费用相同，所以实质层看不出来，只有未分层的 `localKeywords` 差异；连走继续，到第 13 步打出 SolarStrike 时，新的出牌身份检查发现同位置身份不同，报成一次「映射」发散并重新对齐。旧办法会直接打出另一张副本。
- 原因（读码）：原版 `Hook.ModifyShuffleOrder` 按 `CombatState.IterateHookListeners` 遍历监听者，牌按各牌堆当前次序列出（洗牌时牌还在弃牌堆里），`PerfectFit` 每次把自己的牌插到列表首位，所以弃牌堆里靠后的那张最终在顶上；Rust（`sts2-kernel/src/commands/card_pile.rs` 洗牌）按洗好之后的次序逐张调用。
- 归因：内核错，高把握。已记入 `docs/KNOWN-ISSUES.md`「未修复」，没有改内核。
- 复现包：`target/lockstep/pm-hr-4026-b/repro/other/player.hand___.localKeywords/f147-s011`。

### 3.2 未分层的副本属性差异还剩什么

第四轮 5 批里，牌的附魔 / 苦痛 / `localKeywords` / `baseEnergyCost` 这类身份字段的未分层差异，旧跑涉及 11 场，新跑只剩 3 场：

- `pm-hr-4026-b f147`：就是 3.1。
- `pm-hr-4026-a f51`、`f81`：不是副本互换，而是 Rust 侧**丢了关键词**——被抽走 / 消耗掉的带 Hexed 苦痛的牌，真游戏仍有外加的 Ethereal（f51，消耗堆）或 Innate+Retain（f81，洗进抽牌堆后），Rust 的 `localKeywords` 变空（f81 的 `keywordsAddedFromOutside` 仍在）。旧跑同样两场就有。没有进实质层，也没有影响映射（新键用有效关键词，f81 两边一致；f51 那张牌之后没被选中或打出）。**未归因**，推断与 Hexed / HexPower 的关键词在离开手牌后的处理有关，没有读码核实，没有记入已知问题。

## 4. 局限

- 只能映射真游戏实际调了选择器的窗口。原版自动全选的窗口靠「Rust 候选数 ≤ 最少选数」对应，这一轮没有出现两边对强制窗口判断不一致的情形，规则本身没有被实际检验。
- 窗口按出现次序一一对应，没有用来源（Rust 响应有 `sourceId`，真游戏选择器拿不到来源）。两边窗口次序不同但牌恰好都对得上时会错配；这一轮没有映射失败，没有见到。
- 身份键里同堆同键的副本按名次对应，名次对不上时取第一张。按定义它们可观察状态相同，但私有字段（如附魔的私有计数）可能不同，键没有比私有字段。
- 出牌身份检查只看被打出的那张；手里其他副本的属性互换要等它被打出或被选中时才会报出。
- 真游戏执行时若上游选择器自己出错（HotKernel 选牌在真游戏候选里找不到），记录可能不完整；这一轮没有出现。
- 没有改 `sts2 step-host`；现有输出（NeedsChoice 响应带 `state`、`derived.costs`、`pendingChoice.candidates/sourcePile`）已经够用，不需要加字段。

## 复现

```bash
dotnet build tools/lockstep-host/LockstepHost.csproj -c Release
tools/lockstep-host/cov_batches.sh target/coverage/batches-pm.txt   # 8 批，清单见上表；已完成的批跳过
python3 -I tools/lockstep_coverage.py diverge -o target/coverage/divergences-pm.json target/lockstep/pm-*/
```

清单 `target/coverage/batches-pm.txt`（每行：标签 种子 phase 生成场数 起始 本批）：

```
pm-hr-4026-b 4026 high-risk 200 100 100
pm-hr-4026-a 4026 high-risk 200 0 100
pm-sweep-7002-a 7002 sweep 200 0 100
pm-sweep-7002-b 7002 sweep 200 100 100
pm-sweep-7001-a 7001 sweep 200 0 100
pm-syn-4026 4026 synergy 58 0 58
pm-sweep-4026-a 4026 sweep 200 0 100
pm-sweep-4026-b 4026 sweep 200 100 100
```

注：`pm-hr-4026-b` 用的二进制还没有加 `repro/pick/` 存包，其余与之后相同；这一批没有映射失败，不影响结果。
