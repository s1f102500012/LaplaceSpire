# 整局冒烟：外壳跑完整一局、内核对拍与战斗语料（2026-12-01）

分支 `tools/laplace-run-smoke`。在摸底工具 `tools/laplace-host-spike/`（见 `host/spike.md`）上补出「整局冒烟」模式，6 个角色 × 10 个固定种子、进阶 10，从开局一路打到死亡或通关。要回答三件事：内核与真游戏在真实对局分布上还有哪些对不上；外壳还有哪些房间 / 分支过不去；简单局外策略加现有求解器能走多远。另外产出一份真实对局分布的战斗根语料。

没有改任何 `sts2-*` Rust 包、`tools/lockstep-host/`、`upstream/`。Rust 二进制用主仓库现成的 `target/release/sts2`（对应 `main` 的 `eabc15b`）。标注同前：「实测」是本轮运行的输出，「读码」是读反编译源码确认的，「推断」是没有验证的判断。运行时机器有负载（另有两个任务，负载 6~8），耗时只当量级。

## 1. 结论

- **跑了 60 局、1090 场战斗**（6 个角色各 10 局，种子 `SMOKE-<角色>-01..10`；协调者中途补了 FOOL，排在其余 50 局之后单独跑）。墙钟合计约 16 分钟（50 局 800 s，FOOL 10 局 82 s），单局中位 13.7 s。
- **结局**：死亡 57 局、**通关 2 局**（储君 `SMOKE-REGENT-04`、亡灵契约师 `SMOKE-NECROBINDER-10`）、对不上后无法继续 1 局（`SMOKE-REGENT-07`）。外壳过不去 0 局、内核不支持 0 局、宿主崩溃 0 局。
- **内核与真游戏对不上，按原因 5 类、35 场**（第 4 节）。其中 2 类（偷牌返还、PenNib 计数）是终局摘要 / 比较口径的问题，战斗过程两边一致；另外 3 类是战斗过程真的分歧：消耗堆里 BOMBARDMENT 回合开始自动打出（1 场）、ENTROPY_POWER 变化手牌（1 场，重解 3 次都在同一处分歧）、BATTLEWORN_DUMMY 事件战提前结束（2 场）。
- **求解器自称的结局与真游戏完全一致**：1086 场有结局的战斗里，自称胜 1033 场全部真游戏胜、自称负 56 场全部真游戏负（另 4 场见第 4 节）。死因几乎都是「找不到胜路」：56 场里首领 26、精英 25、普通 5。
- **整局两个分支都走通了**：死亡 57 次、整局胜利 2 次（真游戏自己走到 TheArchitect → `RunManager.WinRun`）。每次运行前后存档目录 / mods 目录 / 模组用户目录比对**全部无差异**；写盘兜底拦截命中 0 次（第 6 节）。
- **语料**：1090 个战斗根，81 种遭遇，`target/laplace-smoke/roots/`（不入库），清单 `roots/manifest.json`。

## 2. 做了什么

### 2.1 工具改动（`tools/laplace-host-spike/`）

| 文件 | 内容 |
|---|---|
| `SmokeRunner.cs`（新） | `--smoke` 批跑：逐局开局 → 先古之民 → 地图 / 房间循环，直到死亡、通关、房间上限（80）或中止；每局从启动时的进度状态开始（结果与批内次序无关）；逐局、逐场追加到 `runs.jsonl` / `fights.jsonl`，`started.txt` 记已开始的局，续跑时跳过已结束的局，开始了却没结束的记「宿主崩溃」不重跑。死亡时照正式游戏补调 `RunManager.OnEnded(false)`（见第 6 节）。`SmokeWriteGuard`：整局结束路径上写盘 / 联网的入口兜底拦截。`--probe-victory`：通关分支的定向探针（本轮有自然通关，没用上） |
| `SmokeFight.cs`（新） | 冒烟的一场战斗：等到第 1 回合可操作 → 抓根并存进语料（附元信息）→ `sts2 bench`（`prod.json` / 首领 `prod-boss.json`，`--dop 4`，不限时）→ 逐步回放（对拍器 `RunRustRouteStep` / `MapRouteAction` / `RouteCardSelector`）→ 胜利那一刻比较终局摘要（对拍器 `PatchCombatEnd` 的 `Hook.AfterCombatEnd` 快照 + `CompareTerminalSummary`，另比终局生命 / 最大生命 / 金币）。对不上时存复现材料并归类；回放中途走不下去时从真游戏当前状态重新抓根、重解剩余部分接着放（在线重解，每场最多 3 次）；抓取失败、求解报错、根导入失败按类中止这一局。`LAPLACE_SMOKE_STEPDIFF=<局>/<层>-<遭遇>` 时这场每步后抓真游戏状态与 Rust 状态做 `diff-state`（对拍器分层，只记实质层），用于定位 |
| `RunShell.cs` | `SpikePolicy.Smoke`：冒烟的地图规则、商店规则、事件第 3 次选择改选最后一项；`game_over` 记录 `HasRunEnded` / 是否胜利房 |
| `SpikeCombat.cs` | `Smoke` 上下文非空时战斗走 `SmokeFight` |
| `LaplaceSpikeProgram.cs` | `--smoke` / `--probe-victory` 入口与参数 |
| `smoke_report.py`（新） | 汇总三张表、写 `roots/manifest.json` 与 `report.json` |

### 2.2 局外策略（固定、确定、可复现）

| 决策 | 规则 |
|---|---|
| 地图 | 只看下一格。生命 ≥ 70%：精英 > 宝箱 > 问号 > 普通 > 商店 > 休息；40%~70%：宝箱 > 问号 > 普通 > 商店 > 休息 > 精英；低于 40%：休息 > 商店 > 宝箱 > 问号 > 普通 > 精英。同类取列号最小的 |
| 卡牌奖励 | 永远拿第 1 张（不跳过） |
| 其他奖励 | 金币、遗物全拿；药水有空槽才拿 |
| 商店 | 按货架次序买第一件买得起的（牌、遗物、有空槽时的药水、删牌），只买一件 |
| 休息处 | 生命低于 70% 休息，否则锻造（升级选牌走测试选牌器：第一张） |
| 事件 | 第一个未锁选项；同一事件第 3 次及以后的选择改选最后一个未锁选项（通常是离开）。加这条是因为试跑时 ABYSSAL_BATHS 反复选 LINGER 把铁甲战士在第 3 层耗死 |
| 宝箱 | 拿第一件遗物 |
| 局外选牌（事件、开战遗物等） | 测试选牌器：取前 max(最少数, 1) 张 |

同一种子两次运行结果逐局相同（实测：试跑的 5 局与正式批的同种子 5 局，终点、死因、战斗数全同）。

### 2.3 跑了什么

```bash
dotnet build tools/laplace-host-spike/LaplaceHostSpike.csproj -c Release
# 试跑：5 个角色各 1 个种子（87 s）
tools/laplace-host-spike/run.sh smoke-t1 --smoke --characters IRONCLAD,SILENT,DEFECT,REGENT,NECROBINDER --seeds 1 --ascension 10 --sts2 $PWD/target/release/sts2 --repo $PWD --out $PWD/target/laplace-smoke-trial
# 正式：5 个角色 × 10 个种子（800 s），FOOL × 10（82 s），可续跑
tools/laplace-host-spike/run.sh smoke-main --smoke --characters IRONCLAD,SILENT,DEFECT,REGENT,NECROBINDER --seeds 10 --ascension 10 --sts2 $PWD/target/release/sts2 --repo $PWD --out $PWD/target/laplace-smoke
tools/laplace-host-spike/run.sh smoke-fool --smoke --characters FOOL --seeds 10 --ascension 10 --sts2 $PWD/target/release/sts2 --repo $PWD --out $PWD/target/laplace-smoke
# 汇总
python3 -I tools/laplace-host-spike/smoke_report.py target/laplace-smoke > target/laplace-smoke/report.md
# 定位某一场（每步 diff-state）
LAPLACE_SMOKE_STEPDIFF=SMOKE-REGENT-06/43-THE_LOST_AND_FORGOTTEN_NORMAL tools/laplace-host-spike/run.sh smoke-diag --smoke --characters REGENT --seeds 1 --seed-start 6 ... --out $PWD/target/laplace-smoke-diag
```

- 试跑 5 局 87 s，按此估 50 局约 15 分钟，没有超过 60 分钟，所以每个角色跑满 10 个种子。
- 正式批跑完后修了一处外壳问题（第 5 节第 1 条：事件战提前结束时外壳读不到结局），把受影响的 2 局（`SMOKE-IRONCLAD-09`、`SMOKE-NECROBINDER-10`）删掉记录后用修好的代码重跑（`--only`）。下面的表都是重跑后的。FOOL 10 局也是修好之后跑的。
- 产物（都在 `target/` 下，不入库）：`target/laplace-smoke/{runs.jsonl,fights.jsonl,started.txt,report.md,report.json}`、`roots/`、`mismatch/`、`trace/<局>.jsonl`（房间级轨迹）、`work/`（每场的根、求解结果、请求）；定位运行在 `target/laplace-smoke-diag/`。

## 3. 汇总表

### 3.1 按角色（实测）

| 角色 | 局数 | 结束方式 | 走到（幕-本幕层，按种子 01..10） | 平均房间 | 平均每局 s |
|---|---|---|---|---|---|
| 铁甲战士 IRONCLAD | 10 | 死亡 10 | 2-16, 2-16, 2-16, 2-8, 2-8, 2-16, 3-9, 2-16, 3-6, 3-15 | 33.4 | 12.2 |
| 静默猎手 SILENT | 10 | 死亡 10 | 3-15, 2-14, 2-8, 2-11, 2-16, 3-13, 2-16, 3-12, 2-11, 2-16 | 34.0 | 18.1 |
| 故障机器人 DEFECT | 10 | 死亡 10 | 2-16, 3-16, 2-16, 3-11, 2-16, 2-14, 3-15, 2-16, 3-13, 3-15 | 38.8 | 19.5 |
| 储君 REGENT | 10 | 死亡 8、通关 1、对不上后无法继续 1 | 3-9, 2-16, 2-13, **3-17 通关**, 2-16, 3-15, 3-15（中止）, 3-9, 3-7, 3-16 | 40.4 | 19.5 |
| 亡灵契约师 NECROBINDER | 10 | 死亡 9、通关 1 | 1-11, 1-17, 2-8, 2-16, 2-16, 2-8, 2-14, 1-13, 2-7, **3-17 通关** | 25.1 | 10.9 |
| FOOL | 10 | 死亡 10 | 2-12, 2-12, 3-7, 2-14, 2-13, 1-17, 2-16, 2-13, 2-16, 3-15 | 31.0 | 8.7 |

- 死在哪：第二幕首领 22 局（THE_INSATIABLE 7、KNOWLEDGE_DEMON 6、KAISER_CRAB 5 等，第 16 层）、第二幕精英 15 局（ENTOMANCER 6、INFESTED_PRISMS 4、DECIMILLIPEDE 4 等）、第三幕首领 7 局、第三幕精英 6 局、第一幕 5 局、普通战 5 局（都是开战生命 1~11 的残血局）。逐局明细在 `target/laplace-smoke/report.md`。
- 内部 ID：`IRONCLAD`、`SILENT`、`DEFECT`、`REGENT`、`NECROBINDER`、`FOOL`（`ModelDb.AllCharacters` 实测有这 6 个）。6 个角色都能正常开局、打完整局，内核没有报任何「不支持」。
- 局外策略很弱（卡牌永远拿第一张、地图只看下一格、精英优先），所以死亡居多是预期内的；本轮目的是冒烟。

### 3.2 按战斗（实测）

总 1090 场；终局摘要比较了 1086 场（其余 4 场：内核没结束 3 场、回放没打完 1 场）；在线重解 1 场（3 次）。

| 房间类型 | 场数 | 真游戏胜 | 胜率 | 求解器自称胜 | 求解耗时中位 ms | 90 分位 | 最大 | 展开节点中位 |
|---|---|---|---|---|---|---|---|---|
| 普通 | 754 | 748 | 99.2% | 748 | 82 | 350 | 1367 | 11 748 |
| 精英 | 225 | 202 | 89.8% | 202 | 293 | 745 | 3529 | 57 945 |
| 首领 | 111 | 83 | 74.8% | 84 | 543 | 1639 | 3683 | 101 529 |

- 按幕：第一幕 531 场（普通 371 / 精英 102 / 首领 58），第二幕 428（302 / 87 / 39），第三幕 131（81 / 36 / 14）。
- 求解耗时是 `sts2 bench` 子进程墙钟（含进程启动，`--dop 4`，有负载），合计 283 s，约占总墙钟的 30%；其余大头是回放里每步一次的 `step-host` 子进程。
- **求解器找不到胜路 56 场**（自称负，照最好路线打，真游戏全部负）：首领 26（THE_INSATIABLE 7、KNOWLEDGE_DEMON 6、KAISER_CRAB 5、TEST_SUBJECT 3、QUEEN 3、VANTOM 1、LAGAVULIN_MATRIARCH 1）、精英 25（ENTOMANCER 6、INFESTED_PRISMS 4、DECIMILLIPEDE 4、MECHA_KNIGHT 3、KNIGHTS 3、TERROR_EEL 2、SOUL_NEXUS 1）、普通 5（开战生命 1~11）。逐场清单（局、层、开战生命、耗时、节点）在 `report.md`「求解器找不到胜路的场次」。几场首领是满血或近满血开战也找不到胜路（如 `SMOKE-IRONCLAD-01` KAISER_CRAB 81/84、`SMOKE-IRONCLAD-10` QUEEN 69/69、`SMOKE-DEFECT-08` THE_INSATIABLE 74/82），这些根适合当求解质量的难例。
- 比较不是空的：终局摘要比较里跑局级流消耗合计 6394 次（958 场非零）、遗物跨战计数比较 621 项、牌组私有数值 76 项、牌组牌 25 378 张、药水栏逐栏都比了。玩家级流只有 1 场有战斗内消耗。

### 3.3 内核与真游戏对不上（最重要的产出）

复现材料都在 `target/laplace-smoke/mismatch/<局>/<层>-<遭遇>-seg<段>-<类>/`：`root.json`（可直接 `sts2 bench` / `step-host`）、`route.json`、`info.json`（类、步号、两边的值）、`rust-last.json`（Rust 最后一步响应，含 `terminalSummary`）、`last-step-request.json`（出问题那一步的完整请求）。定位运行的逐步差异在 `target/laplace-smoke-diag/mismatch/.../*-stepdiff/`。

| # | 类 | 场数 | 现象 | 复现（相对 `target/laplace-smoke/`） | 初步判断 |
|---|---|---|---|---|---|
| 1 | 终局:deck（偷牌返还） | 19（THIEVING_HOPPER_WEAK 共 27 场，其余 8 场两边一致） | 盗贼跳蚤偷了一张牌、之后被打死：内核 `deck.end + returnedByThiefDeath` 比真游戏 `Hook.AfterCombatEnd` 时的牌组多那张被偷的牌 | `mismatch/SMOKE-IRONCLAD-04/20-THIEVING_HOPPER_WEAK-seg0-terminal` | **比较口径错，战斗过程一致**（读码确认）。`SwipePower.BeforeDeath` 调的 `RunState.AddCard` 只把牌登记回跑局的牌集合，不放进牌组；真正回到牌组是靠它同时加的 `SpecialCardReward`，玩家在奖励界面领取时经 `CardPileCmd.Add(…, Deck)` 加入（实测：轨迹里这些战斗的奖励都有 `SpecialCardReward`，领取后牌组里有那张牌）。所以 `reference/terminal-summary` 第 3 节「原版在战斗内立即加回牌组」与第 9 节第 3 条的口径不对：`returnedByThiefDeath` 应当按「战后奖励才回来」处理（与偷回的金币同类），比较时不该并进牌组。另外还牌走的是 `CardPileCmd.Add`，会触发「牌进牌组」的遗物（LuckyFysh 等，推断），第 9 节第 3 条「大概率不触发」也要改 |
| 2 | 终局:relicCounters（PenNib） | 11（全在 `SMOKE-DEFECT-07` 拿到 PEN_NIB 之后的每一场） | `PEN_NIB.AttacksPlayed`：内核 10 / 20 / 21 / 17…，真游戏 0 / 0 / 1 / 7…，差值总是 10 的倍数 | `mismatch/SMOKE-DEFECT-07/27-INFESTED_PRISMS_ELITE-seg0-terminal` | **导出值没取模，战斗行为一致**（读码确认）。原版 `PenNib.AttacksPlayed` 的 setter 存 `value % 10`；内核 `PenNib._attacksPlayed` 只加不取模，判断用 `next % 10 == 0`，所以第 10 次加倍伤害的时机对（每场从真游戏重新导入，不会累积到下一场）。终局摘要 / 导出应取模；另外这个键进局面哈希时，只差 10 次的局面会被当成不同（推断，只影响去重效率） |
| 3 | 结局:真游戏已结束而内核未结束（BOMBARDMENT） | 1 | THE_LOST_AND_FORGOTTEN：路线第 22 步时真游戏胜利，内核里 THE_LOST 还剩 17 血 | `mismatch/SMOKE-REGENT-06/43-THE_LOST_AND_FORGOTTEN_NORMAL-seg0-terminal`；逐步：`target/laplace-smoke-diag/mismatch/SMOKE-REGENT-06/43-THE_LOST_AND_FORGOTTEN_NORMAL-seg0-stepdiff/s012-*` | **内核分歧**（逐步对拍定位到第 12 步）。第 12 步是结束回合；第 3 回合开始时消耗堆里的 BOMBARDMENT+1 应自动打出（原版 `Bombardment.AfterAutoPrePlayPhaseEnteredEarly` → `CardCmd.AutoPlay`，目标为空时用 CombatTargets 流在 `HittableEnemies` 里抽）。真游戏打出了（打 THE_LOST 22，CombatTargets 计数 21→22），内核没有打（没有伤害记录，计数不动）。此前第 2 回合两边都打出了；差别是第 2 回合里 THE_FORGOTTEN 已死。推断与「自动打出的牌目标处理」有关（`8d38239` 改过 AnyEnemy 自动打出的目标逻辑），没有读内核代码确认 |
| 4 | 回放:live_map_fail（ENTROPY_POWER） | 1（同一场，在线重解 3 次后每段都在同一类地方分歧，这局中止） | TEST_SUBJECT_BOSS：路线要出的牌真游戏手牌里没有 | `mismatch/SMOKE-REGENT-07/48-TEST_SUBJECT_BOSS-seg0-live_map_fail`（另有 seg1~3）；逐步：`target/laplace-smoke-diag/mismatch/SMOKE-REGENT-07/48-TEST_SUBJECT_BOSS-seg*-stepdiff/` | **内核分歧**。四段的第一处实质差异都在「带选择的结束回合」之后、只有 `player.hand[*].cardId`：Rust 窗口来源是 `POWER.ENTROPY_POWER`（`PlayerTurnStart`，从手牌选 1 张变化），原版 `EntropyPower.AfterPlayerTurnStart` → `CardCmd.TransformToRandom(…, CombatCardGeneration)`。变化出来的牌两边不同（如 Rust PARRY / 真游戏 SEEKING_EDGE），同步的流计数差异没有出现在实质层。推断：储君的变化候选池或抽取方式与原版不同；没有逐张核对 |
| 5 | 结局:真游戏已结束而内核未结束（BATTLEWORN_DUMMY） | 2 | BATTLEWORN_DUMMY 事件战（限时假人 BATTLE_FRIEND_V1）：第 2~3 回合真游戏战斗已经结束、回到事件房，内核里假人还剩血（16 等）、计时还剩 1 | `mismatch/SMOKE-IRONCLAD-09/36-BATTLEWORN_DUMMY_EVENT_V1_ENCOUNTER-seg0-terminal`、`mismatch/SMOKE-NECROBINDER-10/37-…-seg0-terminal` | **未定**。真游戏这时 `RanOutOfTime = false`，事件按「胜利」收尾，说明不是超时逃跑；逐步 diff 在战斗结束前那一步两边没有实质差异。可能是真游戏在结束回合时假人就死了（内核少算伤害或少了某个回合末效果），也可能是 `RealCombatDriver` 在这种「事件战结束、恢复父事件」时提前返回、抓到的是结束前的状态。需要单独对拍，这一类的复现材料齐全 |

- 「求解器自称胜而真游戏负 / 反之」：**0 场**。唯一自称胜而没有打赢的是第 4 类中止的那场（没打完，不是负）。
- 「回放走到一半走不下去」：1 场（第 4 类）。0 次映射失败出现在其他场次；`pick_map_fail`、`rust_route_broken` 都是 0。
- 内核报「不支持」、导入失败、抓取失败：**0 次**。
- 未追踪的遗物跨战计数（内核没有那个键，只记了真游戏的值，不算对不上）：BOOK_OF_FIVE_RINGS.CardsAdded（80 场）、FISHING_ROD.CombatsSeen（80）、WINGED_BOOTS.TimesUsed（67）、LAVA_ROCK.HasTriggered（36）、LASTING_CANDY.CombatRewardsSeen（7）、FUR_COAT.FurCoatActIndex（7）。都是战斗外或战后用的。

## 4. 外壳问题清单

| # | 问题 | 现象 | 处理 |
|---|---|---|---|
| 1 | 事件战结束后外壳读不到结局 | BATTLEWORN_DUMMY 的事件战结束、回到事件房后，`RealCombatDriver.GetLiveOutcome` 仍报 Ongoing，下一步执行时抛 `Local player not found in combat`，外壳按「回放失败」去在线重解，再等不到可操作，整局中止（正式批里 2 局） | **已修**：执行出错或执行后发现 `CombatManager` 已不在战斗中 / 当前战斗不是这一场，就按「战斗已结束」处理（`EndedWithoutOutcome`，玩家活着算胜），照常比终局。修后这 2 局都能继续，其中 `SMOKE-NECROBINDER-10` 打到通关 |
| 2 | 界面单例不判空的事件 | 游戏日志 `[ERROR] NullReferenceException` 共 25 行：CRYSTAL_SPHERE（`NCrystalSphereScreen.ShowScreen`）9、AMALGAMATOR（`NGame.Instance.ScreenShakeTrauma`）9、TRIAL（`NEventRoom.Instance.Layout`）3、WATERFALL_OF_OBVIOUS_SECRETS（`NEventRoom.Instance.SetPortrait`）3、PUNCH_OFF（`NGame.Instance`）1 | **绕过、没修**：异常被 `TaskHelper.LogTaskExceptions` 吞掉，事件选项的效果只执行到出错那行；事件没结束，外壳再选，到第 3 次改选最后一项离开。这些局在这些事件上与正式游戏**不一致**（例如 AMALGAMATOR 没合成打击、CRYSTAL_SPHERE 小游戏没玩）。要修得照 AlphaDefect `GameShim` 造界面单例假对象 + `FakeScreens`（摸底文档第 7 节第 11、12 条） |
| 3 | 商店同步器的残留货架 | 游戏日志 `[WARN] Entered a merchant while a merchant was already active!` 2 次（铁甲战士批里） | 没查清。`MerchantSynchronizer` 的货架只在 `MerchantRoom.Exit`（保真补丁已让它走正式分支）里清空；按读码不该残留。推断某个离开商店的路径没走 `Exit`。影响：那一层的地图点历史可能少记未购商品（同摸底 3.2 节的现象），不影响随机数与战斗 |
| 4 | 三选一卡包（`FromChooseABundleScreen`） | 仍是测试模式行为（永远选第一包） | 记下、没修（同摸底）。本轮没有单独统计走到它的次数 |
| 5 | 事件反复选第一项耗死 | 试跑 ABYSSAL_BATHS 选 LINGER 11 次直到死亡 | 改策略：同一事件第 3 次起选最后一项 |
| 6 | 测试模式下死亡不调 `OnEnded` | 见第 5 节 | 外壳补调 |

过得去、没有问题的：先古之民（6 个角色的开局 + 第二、三幕 Ancient 点）、69 种事件（含事件中开战：BATTLEWORN_DUMMY、INFESTED_AUTOMATON、THE_LANTERN_KEY 等）、商店（买牌 / 遗物 / 药水 / 删牌）、休息、宝箱、换幕（第一→二→三幕）、第三幕首领后进 TheArchitect、整局胜利。`宿主崩溃` 0 次、原生陷阱（退出码 97）0 次。

## 5. 死亡与整局结束两个分支

### 5.1 死亡（57 次）

- 原版（读码）：玩家死时 `CreatureCmd.Kill` → 全部玩家死亡 → `CombatManager.LoseCombat()`（挂 `PendingLoss`，安全点上触发 `CombatEnded`）；然后**只在 `TestMode.IsOff` 时**停音乐、播放死亡音效、调 `RunManager.OnEnded(isVictory:false)`、`NRun.Instance.ShowGameOverScreen`。
- 离线宿主是测试模式，所以原版这里**不调 `OnEnded`**。外壳补的东西：
  1. `FinishRoom` 发现 `IsGameOver` 就返回「整局结束」，按当前房间记死因（战斗房记遭遇；事件里被耗死记事件房）。
  2. 照正式游戏补调一次 `RunManager.OnEnded(false)`（前提：`HasRunEnded` 为假、`ShouldSave` 为假）。它做的事：标记 `HasRunEnded`、`ToSave(null)`、按败给的遭遇标「首次见到的敌人」（只改内存里的玩家对象）、`ShouldSave` 为假时跳过全部写盘段、`DailyTime` 为空时跳过每日上传。返回 `success=false`（因为没走进度更新）。
  3. 下一局前 `RunManager.CleanUp(graceful:false)`，进度状态恢复成启动时的。

### 5.2 整局胜利（2 次，自然通关）

- 原版（读码 + 实测轨迹）：最后一幕首领打完 → 奖励为空（实测 `offered: []`）→ 外壳照 `NRewardsScreen` 调 `ActChangeSynchronizer.SetLocalPlayerReady()` → `RunManager.EnterNextAct()` 在最后一幕时进 `EventRoom(TheArchitect)`（不是 `EnterAct`）→ 事件有 2 页对话 + `PROCEED`（实测 `THE_ARCHITECT.dialogue.0`、`.dialogue.1`、`PROCEED`）→ `TheArchitect.WinRun` → `RunManager.WinRun()`：`OnEnded(isVictory:true)` → `GuaranteeKillAllPlayers()`（强制杀死全部玩家）→ `NRun.Instance?.ShowGameOverScreen`（空，跳过）。
- 外壳不需要补任何东西：现有的「首领房奖励领完 → `SetLocalPlayerReady`」和事件选项逻辑就能走完。判定胜利用 `HasRunEnded && CurrentRoom.IsVictoryRoom`（玩家此时也是死亡状态，生命 0，不能只看 `IsGameOver`）。
- `TheArchitect.OnRoomEnter` 里的 `StatsManager.RefreshGlobalStats` 在 `SteamInitializer.Initialized` 为假时直接返回；`ScoreUtility.CalculateScore` 只是计算。

### 5.3 写盘路径清单（第一次跑到死亡之前读码列出）

| 路径（读码） | 触发 | 处理 |
|---|---|---|
| `SaveManager.UpdateProgressWithRunData`（进度存档） | `OnEnded` | 在 `if (ShouldSave)` 里；外壳 `ShouldSave` 恒为假。另有 `SmokeWriteGuard` 前缀拦截（命中 0） |
| `RunHistoryUtilities.CreateRunHistoryEntry` → `SaveManager.SaveRunHistory`（历史记录文件） | `OnEnded` | 同上，两个都拦截（命中 0） |
| `MetricUtilities.UploadRunMetrics` / `UploadSettingsMetric` / `UploadEpochMetric`（联网上传） | `OnEnded`、进度 | 同上，拦截（命中 0） |
| `SaveManager.DeleteCurrentRun`（删当前存档） | `OnEnded` | 同上，拦截（命中 0） |
| `AchievementsHelper.AfterRunEnded`（成就） | `OnEnded` | 在 `ShouldSave` 段里；v0.114.0 方法体为空（摸底） |
| `StatsManager.IncrementArchitectDamage` → Steam 统计 | 胜利时 `OnEnded` | 在 `ShouldSave` 段里；拦截（命中 0）；Steam 未初始化 |
| `DailyRunUtility.UploadScore`（每日排行） | `OnEnded` 且 `DailyTime` 有值 | 不是每日挑战，`DailyTime` 为空 |
| `NRun.ShowGameOverScreen`、死亡音效 | 死亡（`TestMode.IsOff`）、胜利 | 测试模式跳过；胜利时 `NRun.Instance?.` 为空 |
| `StatsManager.RefreshGlobalStats` → Steam | 进 TheArchitect | `SteamInitializer.Initialized` 为假直接返回 |
| `NMainMenu` / `NMultiplayerSubmenu` 的放弃旧局处理 | 主菜单 | 不在流程上 |
| 摸底文档第 4 节的其余路径（自动存档、回放写出、Godot 文件接口、Sentry 等） | — | 同摸底，不变 |

**实测**：所有宿主运行（试跑 2 次、正式批 1 次、FOOL 2 次、重跑 1 次、定位 4 次）运行前 `pgrep -x "Slay the Spire 2"` 都没有游戏进程，`run.sh` 运行后的比对**全部无差异**（存档目录 5308 项、mods 目录 503 项、模组用户目录 75 项）。第一次死亡是第一次试跑的第 1 局（ABYSSAL_BATHS），跑完立刻看了比对：无差异。第一次通关在正式批里（`SMOKE-REGENT-04`），批跑结束后比对无差异。`SmokeWriteGuard` 的命中次数全程 0（即这些入口一次都没有被调到，`ShouldSave` 这道门已经挡住）。

## 6. 语料

- 位置：`target/laplace-smoke/roots/<局>/<总层号>-<遭遇>.json`（同层重复时加 `-2`），旁边 `.meta.json` 记局、角色、种子、进阶、幕、总层 / 本幕层、房间类型、遭遇、父房间（事件战时为 `EventRoom`）、开战生命、地图坐标、根的哈希、游戏版本。根本身未加字段，可直接 `sts2 bench` / `step-host`（已带 `actIndex` / `mapCol` / `mapRow`）。
- 清单：`target/laplace-smoke/roots/manifest.json`（每个根的元信息 + 真游戏胜负、求解器自称、对不上的类；以及按角色 / 幕 / 房间类型的汇总）。
- 规模：**1090 个根，81 种遭遇**，约 61 MB。都是开战第 1 回合可操作时抓的（开战钩子里的局外选牌已经做完）。

| 角色 | 第一幕 普/精/首 | 第二幕 普/精/首 | 第三幕 普/精/首 | 合计 |
|---|---|---|---|---|
| 铁甲战士 | 61/17/10 | 45/15/8 | 10/3/1 | 170 |
| 静默猎手 | 58/20/10 | 52/14/6 | 10/7/1 | 178 |
| 故障机器人 | 63/17/10 | 58/21/9 | 24/8/3 | 213 |
| 储君 | 57/22/10 | 60/16/9 | 26/12/6 | 218 |
| 亡灵契约师 | 63/16/8 | 33/11/3 | 4/2/2 | 142 |
| FOOL | 69/10/10 | 54/10/4 | 7/4/1 | 169 |

- 分布偏向前两幕（第三幕只占 12%），因为局外策略弱、多数局死在第二幕首领前后。卡组是「永远拿第一张奖励牌」长出来的，与真人玩家的卡组分布不同。
- 第一幕的选择：60 局里 UNDERDOCKS 与 OVERGROWTH 都出现了；第二、三幕在 v0.114.0 只有 HIVE、GLORY。

## 7. 已知边界

1. 局外策略固定且弱，语料的卡组 / 遗物分布不代表真人对局；第三幕根少。
2. 在线重解只在「回放中途走不下去」时触发；从中途抓的根导入时，内核终局摘要的「开战」口径是那一刻（`reference/terminal-summary` 第 9 节第 1 条），真游戏一侧的流计数基线也取那一刻，所以分段后的终局比较是「最后一段」的口径；「战斗中生成的药水」标记跨段不连续。
3. 第 4 节第 2 条那几种事件的效果被截断，经过它们的局在之后与正式游戏不一致（之后的战斗根仍是真游戏当时的真实状态，只是这个状态正式游戏到不了）。
4. 回放每步起一次 `sts2 step-host` 子进程（O(n²)），占了大头时间；正式外壳应换常驻句柄。
5. 「事件战结束后读不到结局」的修法是外壳侧判定，`RealCombatDriver` 本身没改；BATTLEWORN_DUMMY 的真正原因见第 3.3 节第 5 类（未定）。
6. 第 3.3 节第 3、4 类的「推断」部分没有读内核代码逐行确认；第 5 类没有结论。
7. `--probe-victory` 写了但没用到（自然通关了）。

## 8. 没验证的东西

- 第 3.3 节第 3 类（BOMBARDMENT）的根因只定位到步，没有读内核代码确认；第 4 类（ENTROPY 变化）没有逐张核对候选池；第 5 类（BATTLEWORN_DUMMY）没有结论。
- 偷牌返还「走 `CardPileCmd.Add` 会触发 LuckyFysh 等」是读码推断，语料里没有同时出现盗贼跳蚤被杀和这类遗物的场次。
- 商店残留货架的警告来源没查清。
- 三选一卡包正式分支、界面单例假对象、Crystal Sphere / FakeMerchant 假界面都没接。
- 进阶 10 以外；多人内容；每日挑战。
- 双首领（DoubleBoss）：本轮的首领房都是单首领，没有核对进阶 10 下有没有走到第二只首领的局。
- 求解耗时有负载、含子进程启动，只当粗略值。
