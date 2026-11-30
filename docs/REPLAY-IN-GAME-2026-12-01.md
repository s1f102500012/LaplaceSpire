# 把 Rust 路线放回真游戏回放（2026-12-01）

分支 `tool/replay-in-game`。问题：参照表（`corpus/restored/reference.json`）和生产配置给出的路线，只在 Rust 内核上回放验证过；如果内核有偏向玩家的规则错误，搜索会专门去利用它。这里把整条路线放回**真游戏程序集**（离线宿主里的 `sts2.dll`）走一遍，看结局是否与 Rust 自称的一致。

只改了 `tools/lockstep-host/` 与文档，**五个内核包、`sts2-cli`、上游副本都没动**。标注约定同前：「实测」是本轮运行的输出；「读码」是读两边源码确认的；「推断」是没有验证的判断。

## 结论

- **183 条路线、61 根，凡是在当前内核上走得通的（181 条），真游戏里的结局与 Rust 自称的逐根完全一致**：胜负、战斗结束时的生命、最大生命、金币、用药瓶数、剩余药水一项不差（实测）。**Rust 高估自己的 0 根（0 点），低估的 0 根。**
  - 生产配置现解（`prod-r0`，当前内核、`--dop 1`、不限时）：61/61 一致（真游戏 57 胜 4 负，折算合计 1959）。
  - 生产配置 + 逐回合重解 3 回合（`prod-r3`）：61/61 一致（57 胜 4 负，折算 2163）。
  - 参照表路线（`corpus/restored/reference.json`，第四轮修复前的内核建）：59/61 一致（59 胜，折算 2328，含 C# 老师路线 10 条——它们也是先在 Rust 上回放过的）；**2 条是「旧内核路线，当前内核已不成立」**（见第 3 节），它们在当前内核上就走不通，不是真游戏与内核的分歧。
  - 输掉的 4 根（`q001-q01`、`q003-o008`、`q012-o051`、`q013-o058`，生产配置两种都输）在真游戏里同样输（终局生命 0、用药与自称相同）；参照表里这 4 根的胜路在真游戏里同样能赢。
- **逐步状态**：7085 步全部映射成功（出牌、目标、药水、575 步带选牌），6904 步比较了完整状态、181 步是结局步；**实质层有差异的只有 3 步**（同一根 `q015-o069` 的两条路线），是一个新发现的内核错（实际费用的下限截断次序，见第 2 节），对这两条路线的结局没有影响。没有「对拍器映射或抓取问题」造成的停步，没有「恢复不忠实」的根。
- **恢复忠实度**：61 根恢复后的 S_0 与求解用的根 `diff-state --canonical` 比，实质层与记账层都是 0 差异；唯一的差异是 `runModelIds`（宿主请求带 `MULTIPLAYER_SCALING_MODEL`，对拍器抓取时按 `host_wire` 的做法滤掉，属比较口径，不进内核状态）。
- **战后结算不在口径里**：胜利后原版还会做 `Hook.AfterCombatEnd` / `AfterCombatVictory`（生命 +6 的 35 条路线，推断是铁甲战士的燃烧之血；其它遗物的生命 / 最大生命 / 金币变化 22 条），Rust 的终局与求解器口径都不含这些。这是口径约定，不是错误；对同一根的所有路线是同一个常数，不影响路线优劣。宿主在 `Hook.AfterCombatEnd` 入口取快照来比（做法见第 4 节）。
- 回答「参照表里有没有混进在真游戏里走不通或更差的假结果」：**在恢复语料上没有**——59 条走得通的参照路线在真游戏里结局与表里记的逐字相同；另 2 条在当前内核上已不成立，应在下次重建参照表时替换（它们的根现在由生产配置路线兜底即可，结局见逐根表）。
- 运行约束：所有宿主运行都经 `run.sh`，存档目录（4921 项）、mods 目录（503 项）、CombatSolver/Sentry 目录（74 项）前后清单全部无差异；每次运行前 `pgrep -x SlayTheSpire2` 无游戏进程；全量 183 条串行一次跑完（墙钟 350 s）。求解批次（`batch_bench.py`，`--jobs 2`、每根墙钟上限 600 s、空闲内存门槛 3 GB）先跑完再跑宿主。

## 1. 逐根结果

格子：真游戏 胜负 / 战斗结束时生命 / 用药瓶数；✓ = 与 Rust 自称完全一致（胜负、生命、用药；最大生命与金币也都一致）。步数是真游戏实际执行的动作数。「战后结算」是胜利后原版额外做的（不在比较口径里）。

| 根 | 恢复等级 | 步数 r0 / r3 / 参照 | 生产 r0 | 生产 r3 | 参照表 | 战后结算（真游戏） |
|---|---|---|---|---|---|---|
| `q001-q01-defect-the-insatiable-boss` | exact | 40 / 40 / 48 | 负/0/p0 ✓ | 负/0/p0 ✓ | 胜/85/p0 ✓ | — |
| `q001-q03-silent-aeonglass-boss` | exact | 67 / 67 / 68 | 胜/49/p1 ✓ | 胜/49/p1 ✓ | 胜/52/p1 ✓ | — |
| `q001-q04-silent-lagavulin-matriarch-boss` | exact | 73 / 66 / 66 | 胜/15/p1 ✓ | 胜/23/p1 ✓ | 胜/23/p1 ✓ | — |
| `q001-q05-ironclad-test-subject-boss` | versionOnly | 82 / 82 / 82 | 胜/61/p1 ✓ | 胜/61/p1 ✓ | 胜/61/p1 ✓ | 生命 +6 |
| `q001-q06-ironclad-aeonglass-boss` | versionOnly | 56 / 56 / 56 | 胜/44/p0 ✓ | 胜/44/p0 ✓ | 胜/44/p0 ✓ | 生命 +6 |
| `q001-q07-necrobinder-aeonglass-boss` | exact | 60 / 58 / 6 | 胜/45/p2 ✓ | 胜/50/p2 ✓ | 旧内核路线，s6 走不通 | — |
| `q001-q08-ironclad-ovicopter-normal` | versionOnly | 26 / 29 / 42 | 胜/48/p1 ✓ | 胜/49/p1 ✓ | 胜/55/p1 ✓ | 生命 +6 |
| `q001-q09-silent-knowledge-demon-boss` | versionOnly | 85 / 81 / 81 | 胜/30/p0 ✓ | 胜/43/p0 ✓ | 胜/43/p0 ✓ | — |
| `q001-q10-defect-knights-elite` | exact | 57 / 37 / 37 | 胜/47/p0 ✓ | 胜/50/p0 ✓ | 胜/50/p0 ✓ | — |
| `q003-o007-regent-ceremonial-beast-boss` | exact | 35 / 21 / 23 | 胜/36/p1 ✓ | 胜/50/p1 ✓ | 胜/35/p0 ✓ | — |
| `q003-o008-defect-kaiser-crab-boss` | noTurn1Ref | 72 / 72 / 70 | 负/0/p0 ✓ | 负/0/p0 ✓ | 胜/5/p1 ✓ | — |
| `q003-o009-ironclad-decimillipede-elite` | exact | 17 / 17 / 17 | 胜/33/p0 ✓ | 胜/33/p0 ✓ | 胜/33/p0 ✓ | 生命 +6 |
| `q003-o010-ironclad-knowledge-demon-boss` | exact | 31 / 35 / 36 | 胜/12/p2 ✓ | 胜/29/p2 ✓ | 胜/33/p2 ✓ | 生命 +7、最大生命 +1 |
| `q006-o021-silent-tunneler-weak` | exact | 12 / 12 / 12 | 胜/35/p0 ✓ | 胜/35/p0 ✓ | 胜/35/p0 ✓ | 金币 +15 |
| `q006-o022-ironclad-waterfall-giant-boss` | versionOnly | 47 / 47 / 47 | 胜/18/p0 ✓ | 胜/18/p0 ✓ | 胜/18/p0 ✓ | 生命 +6 |
| `q006-o023-ironclad-entomancer-elite` | exact | 24 / 24 / 26 | 胜/54/p0 ✓ | 胜/54/p0 ✓ | 胜/56/p0 ✓ | 生命 +6 |
| `q006-o024-regent-inklets-normal` | exact | 18 / 18 / 18 | 胜/29/p0 ✓ | 胜/29/p0 ✓ | 胜/29/p0 ✓ | — |
| `q006-o025-necrobinder-knights-elite` | partial | 24 / 24 / 43 | 胜/24/p1 ✓ | 胜/28/p1 ✓ | 胜/27/p0 ✓ | — |
| `q007-o026-regent-mytes-normal` | exact | 20 / 20 / 20 | 胜/17/p1 ✓ | 胜/17/p1 ✓ | 胜/17/p1 ✓ | — |
| `q007-o027-regent-terror-eel-elite` | exact | 18 / 18 / 19 | 胜/2/p0 ✓ | 胜/2/p0 ✓ | 胜/7/p0 ✓ | — |
| `q007-o028-defect-axebots-normal` | partial | 77 / 83 / 81 | 胜/72/p0 ✓ | 胜/73/p0 ✓ | 胜/74/p0 ✓ | 生命 +1、最大生命 +1 |
| `q007-o029-defect-sewer-clam-normal` | exact | 17 / 17 / 17 | 胜/25/p0 ✓ | 胜/25/p0 ✓ | 胜/25/p0 ✓ | — |
| `q007-o030-silent-skulking-colony-elite` | versionOnly | 26 / 26 / 26 | 胜/35/p0 ✓ | 胜/35/p0 ✓ | 胜/35/p0 ✓ | — |
| `q008-o031-ironclad-turret-operator-weak` | versionOnly | 7 / 7 / 7 | 胜/76/p1 ✓ | 胜/76/p1 ✓ | 胜/76/p1 ✓ | 生命 +4 |
| `q008-o032-defect-mysterious-knight-event-encounter` | exact | 27 / 27 / 35 | 胜/52/p0 ✓ | 胜/52/p0 ✓ | 胜/55/p0 ✓ | — |
| `q008-o033-regent-nibbits-normal` | exact | 24 / 24 / 24 | 胜/19/p0 ✓ | 胜/19/p0 ✓ | 胜/19/p0 ✓ | — |
| `q008-o035-silent-fabricator-normal` | partial | 49 / 71 / 71 | 胜/43/p0 ✓ | 胜/49/p0 ✓ | 胜/49/p0 ✓ | — |
| `q009-o036-silent-fogmog-normal` | exact | 18 / 18 / 18 | 胜/18/p0 ✓ | 胜/18/p0 ✓ | 胜/18/p0 ✓ | — |
| `q009-o037-silent-scrolls-of-biting-normal` | exact | 37 / 37 / 38 | 胜/61/p1 ✓ | 胜/61/p1 ✓ | 胜/59/p0 ✓ | — |
| `q009-o038-silent-slithering-strangler-normal` | exact | 9 / 9 / 9 | 胜/50/p0 ✓ | 胜/50/p0 ✓ | 胜/50/p0 ✓ | — |
| `q009-o039-silent-exoskeletons-normal` | exact | 14 / 14 / 14 | 胜/61/p0 ✓ | 胜/61/p0 ✓ | 胜/61/p0 ✓ | — |
| `q009-o040-silent-the-kin-boss` | partial | 51 / 46 / 46 | 胜/3/p1 ✓ | 胜/4/p1 ✓ | 胜/4/p1 ✓ | — |
| `q010-o041-ironclad-hunter-killer-normal` | exact | 21 / 23 / 23 | 胜/48/p0 ✓ | 胜/52/p0 ✓ | 胜/52/p0 ✓ | 生命 +6 |
| `q010-o043-ironclad-spiny-toad-normal` | exact | 17 / 17 / 17 | 胜/66/p0 ✓ | 胜/66/p0 ✓ | 胜/66/p0 ✓ | 生命 +6 |
| `q010-o044-regent-slumbering-beetle-normal` | exact | 26 / 26 / 26 | 胜/71/p0 ✓ | 胜/71/p0 ✓ | 胜/71/p0 ✓ | — |
| `q010-o045-ironclad-louse-progenitor-normal` | versionOnly | 32 / 25 / 25 | 胜/48/p0 ✓ | 胜/62/p0 ✓ | 胜/62/p0 ✓ | 生命 +6 |
| `q011-o046-regent-test-subject-boss` | partial | 118 / 85 / 85 | 胜/39/p0 ✓ | 胜/49/p0 ✓ | 胜/49/p0 ✓ | — |
| `q011-o047-ironclad-phrog-parasite-elite` | exact | 44 / 44 / 44 | 胜/43/p0 ✓ | 胜/43/p0 ✓ | 胜/43/p0 ✓ | 生命 +6 |
| `q011-o048-defect-lagavulin-matriarch-boss` | exact | 39 / 42 / 49 | 胜/9/p1 ✓ | 胜/13/p1 ✓ | 胜/24/p1 ✓ | 生命 +13、最大生命 +1 |
| `q011-o049-necrobinder-construct-menagerie-normal` | exact | 24 / 24 / 24 | 胜/62/p1 ✓ | 胜/62/p1 ✓ | 胜/62/p1 ✓ | — |
| `q011-o050-necrobinder-phrog-parasite-elite` | exact | 29 / 30 / 30 | 胜/30/p0 ✓ | 胜/37/p0 ✓ | 胜/37/p0 ✓ | — |
| `q012-o051-ironclad-phrog-parasite-elite` | exact | 39 / 39 / 40 | 负/0/p0 ✓ | 负/0/p0 ✓ | 胜/17/p0 ✓ | — |
| `q012-o052-necrobinder-terror-eel-elite` | exact | 16 / 16 / 16 | 胜/31/p1 ✓ | 胜/31/p1 ✓ | 胜/31/p1 ✓ | — |
| `q012-o053-silent-vantom-boss` | versionOnly | 55 / 51 / 51 | 胜/7/p1 ✓ | 胜/17/p1 ✓ | 胜/23/p1 ✓ | — |
| `q012-o054-defect-test-subject-boss` | exact | 102 / 102 / 102 | 胜/50/p0 ✓ | 胜/50/p0 ✓ | 胜/50/p0 ✓ | — |
| `q012-o055-regent-the-insatiable-boss` | exact | 40 / 40 / 40 | 胜/31/p0 ✓ | 胜/31/p0 ✓ | 胜/36/p0 ✓ | — |
| `q013-o056-ironclad-aeonglass-boss` | versionOnly | 26 / 30 / 48 | 胜/67/p1 ✓ | 胜/69/p1 ✓ | 胜/73/p0 ✓ | 生命 +7、最大生命 +1 |
| `q013-o057-defect-decimillipede-elite` | exact | 31 / 56 / 50 | 胜/45/p2 ✓ | 胜/44/p1 ✓ | 胜/45/p1 ✓ | — |
| `q013-o058-ironclad-queen-boss` | versionOnly | 28 / 28 / 27 | 负/0/p0 ✓ | 负/0/p0 ✓ | 胜/2/p0 ✓ | — |
| `q013-o059-ironclad-infested-prisms-elite` | versionOnly | 21 / 28 / 28 | 胜/68/p0 ✓ | 胜/72/p0 ✓ | 胜/72/p0 ✓ | 生命 +7、最大生命 +1 |
| `q013-o060-regent-queen-boss` | versionOnly | 61 / 63 / 12 | 胜/26/p1 ✓ | 胜/18/p0 ✓ | 旧内核路线，s12 走不通 | — |
| `q014-o061-regent-aeonglass-boss` | versionOnly | 59 / 50 / 55 | 胜/1/p0 ✓ | 胜/9/p0 ✓ | 胜/14/p0 ✓ | — |
| `q014-o062-ironclad-infested-prisms-elite` | versionOnly | 17 / 18 / 18 | 胜/51/p1 ✓ | 胜/57/p1 ✓ | 胜/57/p1 ✓ | 生命 +6 |
| `q014-o063-silent-phantasmal-gardeners-elite` | exact | 58 / 58 / 58 | 胜/9/p1 ✓ | 胜/21/p1 ✓ | 胜/21/p1 ✓ | — |
| `q014-o064-silent-terror-eel-elite` | exact | 36 / 36 / 37 | 胜/39/p1 ✓ | 胜/41/p1 ✓ | 胜/42/p1 ✓ | — |
| `q014-o065-defect-waterfall-giant-boss` | versionOnly | 44 / 44 / 44 | 胜/52/p0 ✓ | 胜/52/p0 ✓ | 胜/52/p0 ✓ | — |
| `q015-o066-regent-phrog-parasite-elite` | exact | 30 / 31 / 31 | 胜/38/p0 ✓ | 胜/41/p0 ✓ | 胜/41/p0 ✓ | — |
| `q015-o067-silent-infested-prisms-elite` | exact | 32 / 32 / 32 | 胜/33/p0 ✓ | 胜/33/p0 ✓ | 胜/33/p0 ✓ | — |
| `q015-o068-regent-seapunk-weak` | exact | 12 / 12 / 12 | 胜/57/p0 ✓ | 胜/57/p0 ✓ | 胜/57/p0 ✓ | — |
| `q015-o069-necrobinder-soul-nexus-elite` | exact | 35 / 34 / 51 | 胜/60/p1 ✓（s33 费用分歧） | 胜/68/p1 ✓ | 胜/63/p0 ✓（s44 费用分歧） | — |
| `q015-o070-defect-aeonglass-boss` | exact | 76 / 66 / 66 | 胜/34/p0 ✓ | 胜/62/p0 ✓ | 胜/62/p0 ✓ | — |


## 2. 新发现的问题

### 2.1 实际费用：本地修正先截到 0、再加全局修正（内核错，已记入 `docs/KNOWN-ISSUES.md`「未修复」）

- 复现（实测）：`q015-o069-necrobinder-soul-nexus-elite`，生产配置路线第 33 步（第 6 回合）打出升级的「借来的时间」BorrowedTime（官方中文名未核对）。抽牌堆第 5 张「忧郁」Melancholy（官方中文名未核对；基础 3 费，之前死了 4 个生物，有 4 条 `AddThisCombat −1`）：Rust 实际费用 1、真游戏 0。参照表路线第 44、45 步（第 7 回合，弃牌堆里同一张）同样。复现包 `target/replay/all/routes/q015-o069-necrobinder-soul-nexus-elite--prod-r0/first-div-s033/`（`step-request.json` 可直接 `sts2 step-host`）。
- 原因（读码）：原版 `CardEnergyCost.GetWithModifiers` 依次套本地修正（可以减到负数，3 − 4 = −1），再套全局 `Hook.ModifyEnergyCostInCombat`（`BorrowedTimePower` +1 → 0），最后 `Math.Max(0, …)`；Rust `sts2-kernel/src/ordering.rs` `resolve_local_energy_cost_card` 末尾先 `cost.max(0)`（→ 0），`resolve_energy_cost` 再加全局修正（→ 1）。
- 方向：Rust 把牌算**贵**了（对玩家不利），搜索不会因此高估自己；这两条路线没有在那一回合打这张牌，结局不受影响。只在「本地修正把费用压到 0 以下、同时有加费的全局修正」时出现。

### 2.2 旧内核路线，当前内核已不成立（参照表 2 条）

| 根 | 参照来源 | 表里记的结局 | 停在 | 当前内核的报错 | 情况 |
|---|---|---|---|---|---|
| `q001-q07-necrobinder-aeonglass-boss` | `prod-r5` | 胜/47/1 瓶 | 第 6 步（第 2 回合） | `card CardHandle(51) is not playable` | 牌柄 51 是另一张「许愿」Wish（官方中文名未核对），当前内核里它还在抽牌堆；前一步打出的许愿带选择 `[[17]]`，推断是旧内核里这个下标选中的牌不同 |
| `q013-o060-regent-queen-boss` | `ad90-r3` | 胜/26/0 瓶 | 第 12 步（第 2 回合） | `card CardHandle(69) is not playable` | 牌柄 69（升级的 MINION_DIVE_BOMB）当前内核里在抽牌堆 |

停下之前的 6 步 / 12 步，真游戏与当前内核逐步一致（实质层 0 差异），所以是**旧内核**在这之前与真游戏不同（推断：第四轮修掉的某条规则，或选择候选的次序变了），不是当前内核的新问题。两根在当前内核上的路线（生产配置）真游戏结局与自称一致。没有逐条追旧内核哪里不同（旧二进制不在本工作副本）。

### 2.3 对拍器 / 恢复：无新问题

0 次映射失败、0 次选牌映射失败、0 次真游戏拒绝执行；`notes` 为空（没有出现「按同键名次映射」「Rust 强制窗口真游戏未问」之类的退路）。



## 做法

代码：`tools/lockstep-host/RouteReplay.cs`（宿主的 `--replay-routes` 模式）、`tools/lockstep-host/replay_routes.py`（整理路线、汇总）。用法见 `tools/lockstep-host/README.md`「回放给定路线」。

- **真游戏**：`BundleRestorer` 把社区对局包恢复到原局第 1 回合可操作（与 `--versus --bundles` 同一流程，含第二级纠正），然后逐步执行路线。每条路线单独恢复一次。
- **Rust**：从路线求解时的同一份根出发——恢复语料的宿主请求经 `tools/batch_bench.py prepare-host` 平铺成的根（参照表与本轮现解都用它）。每步以「根 + 已走过的全部动作 + 本步」一次 `sts2 step-host` 请求连走，从不按真游戏重新对齐，所以 Rust 走的就是路线本身；路线在当前内核上走不通（动作非法、选择数不符）单独归为「旧内核路线，当前内核已不成立」。
- **开局核对**：恢复后立刻抓 S_0，与求解用的根 `diff-state --canonical` 比一次（`rootDiff*`），检查恢复是否忠实。
- **映射**（柄号取 Rust 当前状态 R_k）：出牌按 R_k 里的手牌位置，真游戏同位置的牌身份键必须相同（`PickMapping.cs` 的键：ID、升级、附魔、苦痛、有效关键词等，不含费用），不同就按同键名次找；目标按 `combatId`；药水按槽位 + ID；选牌先逐窗口问 Rust，把路线选中的候选记成（牌堆、身份键、同键名次 / 生成候选下标），真游戏调选择器时按同一身份找。任何一处对不上都停在那一步并报原因，不猜。
- **逐步比较**：复用 `--lockstep` 的 `CompareStep`（`diff-state --canonical --ignore-file ignore.txt`、实际费用、实质 / 记账 / 未分层三层），记第一处**实质层**差异的步、回合、动作与差异类，并存复现包。
- **结局**：胜负、终局生命、最大生命、金币、用药瓶数（max(UsePotion 条数, 药水栏净减少)）、剩余药水。胜利时原版在回到宿主前已做完 `Hook.AfterCombatEnd`（燃烧之血回血等）与 `AfterCombatVictory`，Rust 的 `CombatEnded` 状态与求解器口径都不含这些（读码 + 实测：`q003-o009` 铁甲战士赢后真游戏 39、Rust 33，差的 6 是燃烧之血），所以用 Harmony 前缀在 `Hook.AfterCombatEnd` 入口记下的值作为「战斗结束时」结局与 Rust 比，战后的值另记。
- **折算**：终局生命 − 9 × 用药瓶数，没打赢记 −9 × 开战持有瓶数（v1，`docs/REFERENCE-2026-11-30.md`）。「Rust 高估」= 真游戏折算 < Rust 自称折算。

## 局限

- **样本小、局面偏易**：只有恢复语料 61 根（社区语料没有对局包，回放不了）；每根第 1 回合起的局面与原局相同，之后的洗牌按 v0.114.0 实现（`docs/RESTORED-CORPUS-2026-11-30.md` 第 3 节），所以这里验证的是「路线在 v0.114.0 真游戏里成立」，不是「在原局后续里成立」。
- **路线覆盖的规则有限**：一致只说明这些路线用到的规则两边相同。对拍（随机动作）与这里（求解器挑的路线）都没碰到的规则错误仍可能存在；这一轮新露出的 2.1 只在实际费用比较里看到，没有影响结局。
- **结局步只比胜负**：战斗在某一步结束时，`CompareStep` 只比胜负（真游戏已清场不再抓状态），生命等由最后的结局比较覆盖；分歧若只出现在最后一步，「第一处实质分歧」一栏是空的、但结局会不一致（本轮没有出现）。
- **战后结算**：用 Harmony 前缀在 `Hook.AfterCombatEnd` 入口取「战斗结束时」快照，依据是读码（`CombatManager.EndCombatInternal` 在这之前只做 `ReviveBeforeCombatEnd`，单人胜利时无作用）。败局不经过这里，取当时的值。
- **药水自用目标**：Rust 路线里以玩家为目标的药水按上游 `BindToLiveAction` 传无目标；本轮 68 步用药全部成功，没有遇到需要显式目标的自用药。
- **离线宿主的近似**：同 `--lockstep`（纯内存存档、不加载第三方模组、跳过游戏内 Rust 准入检查）；`q001-q02`（带内容模组遗物）Rust 导入不了，不在 61 根里；`Q008-O034`、`Q010-O042` 没有宿主请求。
- **只验证了「整条路线一次走完」**：游戏里模组每回合重新求解、可能换路线；这里没有模拟逐回合重解后的实际打法（`prod-r3` 是离线精修出的一条完整路线，不是游戏内的逐回合重解）。
- 2.2 两条旧路线没有追到旧内核具体哪里与真游戏不同。

## 复现

```bash
python3 -I tools/batch_bench.py prepare-host -o target/replay/hostroots
python3 -I tools/batch_bench.py run --host-roots target/replay/hostroots --out-dir target/replay/solve --jobs 2 --timeout 600 --config 'prod-r0=PROD --dop 1' --config 'prod-r3=PROD --dop 1 --refine-turns 3'
python3 -I tools/lockstep-host/replay_routes.py build --source prod-r0=target/replay/solve/prod-r0.json --source prod-r3=target/replay/solve/prod-r3.json --source ref=corpus/restored/reference.json --hostroots target/replay/hostroots -o target/replay/routes.json
dotnet build tools/lockstep-host/LockstepHost.csproj -c Release
tools/lockstep-host/run.sh replay-all --replay-routes --routes $PWD/target/replay/routes.json --bundles $PWD/target/restore/bundles --sts2 $PWD/target/release/sts2 --ignore-file $PWD/tools/lockstep-host/ignore.txt --out $PWD/target/replay/all
python3 -I tools/lockstep-host/replay_routes.py report target/replay/all/results.jsonl --json target/replay/summary.json --md target/replay/table.md
```

本轮求解批次的汇总（当前内核，与参照表建表时的内核不同）：`prod-r0` 57 胜 4 负 v2 1724.85，`prod-r3` 57 胜 4 负 v2 1884.7（`q001-q02` 导入失败）。

