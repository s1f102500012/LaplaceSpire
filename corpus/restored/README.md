# 恢复出的社区原局（第 1 回合真实根）

这批根是玩家公开上传的真实对局，在本机 **v0.114.0 的真游戏逻辑**上恢复到**原局第 1 回合可操作**的那一刻（含手牌与抽牌堆的逐张顺序、洗牌随机数流），再用模组自己的抓取器导出。和 `corpus/community/`（同阵容、内核按种子重新洗牌的「新局面」）不同，这里的牌序、敌人首招、随机数流状态都来自原局。

恢复方法、逐字段核对与 C#/Rust 对比结果见 [`docs/RESTORED-CORPUS-2026-11-30.md`](../../docs/RESTORED-CORPUS-2026-11-30.md)。

## 文件

| 路径 | 内容 |
|---|---|
| `roots/<名字>.json` | 根状态：`LiveStateJson` + 宿主元数据（与 `--lockstep --export-roots` 同一写法）。`sts2 solve` / `sts2 bench` 直接读 |
| `host-requests/<名字>.json` | `sts2 solve-host` 的完整请求：同一份状态，加上游 `PolicyMapper` 在模组默认设置（最长求解 30 秒、并行度 4）下映射出的生产策略与预算 |
| `teacher-csharp.json` | 老师路线：每场 C# 求解器（`HotSearchCoordinator`，模组默认设置，30 秒、并行度 4）的整条路线转成的 Rust `PlannedAction` 序列与验证结果。`actions` 在 `roots/` 导入的状态上转换，`hostActions` 在 `host-requests/` 导入的状态上转换（柄号各自对应）；`verified` = HotKernel 轨迹回放与 Rust 回放的胜负、终局生命、用药都与 C# 裁判一致（64 场里 63 场，从宿主请求转换 61 场；2026-11-30 用三轮修复后的内核重新生成，见 `docs/LOCKSTEP-COVERAGE-2026-11-30.md` 第 7 节。唯一不一致的 Q001-Q02 是根状态带 `RELIC.DEPRECATED_RELIC`，Rust 导入即报不支持；Q008-O034、Q010-O042 没有宿主请求文件，所以宿主请求一栏是 61。原有动作序列的 56 场 `actions` / `hostActions` 与旧文件逐项相同，新增 7 场有了动作序列），`root`/`host` 下记不一致的原因与第一处状态分歧。格式可直接给 `sts2 audit-divergence --reference`（取 `actions`）或 `sts2 teacher-convert --audit`（宿主请求时取 `hostActions`）。生成与结论见 `docs/CSHARP-TEACHER-2026-11-30.md` |
| `reference.json` | 「已知最好结果」参照表（2026-12-01 V3 重建，口径 v2；候选为生产配置 15 万 / 30 万 / 200 万 × 不重解 / 重解 3 回合 + 15 万重解 5 回合，另增量并入 V2 表里仍更好的旧路线 `v2-legacy` 3 根与回合内去重后的新默认候选 `clone1-*`，参照 v2 合计 2079.45、全胜）：候选为 Rust 各搜索配置（走宿主请求，即带幕序号与地图坐标）与 C# 老师路线（`csharp-teacher`，`hostActions` 在当前内核上回放打分，只取 `hostVerified` 的）中最好的；每根记来源、v2 默认版与字面版、胜负、终局生命、用药、节点、动作序列（动作的牌柄对应宿主请求导入的状态）与各候选摘要，顶层有内核提交、命令与调试集 / 保留集划分 `split`。生成见仓库根 `README.md` 与 `docs/REFERENCE-V3-2026-12-01.md` |
| `manifest.json` | 每场一条：来源、角色、遭遇、进阶、录制时的游戏/求解器版本、恢复一致性等级与纠正记录、Rust 能否导入、包里记录的参考数字 |

名字 = `<批次>-<条目>-<角色>-<遭遇>`，小写。

## 来源与许可

- 上游：CombatSolver（《杀戮尖塔 2》战斗求解模组），MIT 许可，<https://github.com/Torch1230/CombatSolver>。
- 材料：该仓库发布页标签 `community-tasks-2026-10-02` 的社区任务资料（23 个 `Q*.zip` 批次包、`community-task-index.json`、`optimization-ranking.csv`）。本地副本不入库。
- 入库的只有恢复后重新抓取的状态与清单。原始对局包、存档、日志、设置都不拷进来。

**隐私**：根状态是模组抓取器的战斗状态字段（牌、遗物、药水、生物、随机数流、解锁卡池），导出前按字段名扫过一遍，没有 `netId`、账号、时间戳、设置、日志、本机路径（`manifest.json` 的生成脚本对每个文件都查，命中就不导出）。保留的随机编号：`reportId`、`sessionId`（上游公开议题里已出现，用于溯源），以及跑局种子 `runRngSeed`/`playerRngSeed`（游戏数据，随机数流由它派生）。`unlocked*` 是这名玩家存档里已解锁的卡/药水池，影响战斗中随机生成的牌，属于战斗状态的一部分。

## 一致性等级（`manifest.json` 的 `level`）

| 等级 | 含义 |
|---|---|
| `exact` | 第 1 回合可操作时，与包里第 1 回合检查点逐字段一致：结构化比较（牌堆逐张、牌的升级/附魔/苦痛/费用/关键词/私有字段、遗物与私有计数、药水、生物与能力、随机数流）没有差异，续用戳按字段比（规范掉两版写法差异后）没有差异。只去掉了不参与结算的噪声（模型表排序号、懒加载缓存与界面文案、`ActFloor`、战斗内部的牌登记表等，类别见文档） |
| `versionOnly` | 牌序完全一致，只剩同一张牌（同 ID、同升级、同位置）的定义差异：动态变量数值或名字、费用、关键词。推断是 v0.111.0 → v0.114.0 的牌改动（如 `Repeat` 改名 `HitCount`、`FIEND_FIRE` 多了计算变量、`SPEEDSTER` 2→3） |
| `partial` | 还有别的差异，逐条列在 `levelReasons` |
| `noTurn1Ref` | 恢复成功，但包里没有第 1 回合开局的检查点（玩家先手动出过牌），只核对了开战时（`combat_start`） |
| `failed` | 恢复失败，没有根 |

`corrections` 列出偏离「v0.114.0 自然开战」的纠正（开战升级对齐、随机数流对齐、第 1 回合挪牌/换生成牌、存档迁移）。为空表示只靠「开战时重排抽牌堆 + 覆盖洗牌流」，其余都是 v0.114.0 自己算出来的。

## 版本差异的含义

- 录制于 **v0.111.0**（CombatSolver 0.44–0.50），恢复用的是 **v0.114.0** 的游戏逻辑。第 1 回合状态一致，**不等于**后续会和原局走一样：之后的洗牌用 v0.114.0 的洗牌实现（两版消耗随机数的方式不同），数值改过的牌、怪在后续回合照新版本结算。
- `reference` 里的数字（旧求解器在第 1 回合根上的预测、「更优路线」的预测）来自 v0.111.0 的数值和旧求解器，**只能当参考**。「更优路线」很多是玩家手动打完前几回合后重新预测的，`improvedFromTurn` 记了比较起点回合；不是 1 的不能和第 1 回合根上的求解直接比。
- `projectedBattleHpLost` 是整场**毛战损**（被治疗回来的不抵扣），所以 `foldedLowerBound*`（开战生命 − 预测战损 − 9 × 用药）只是折算终局生命的下界。同口径比较请用 `tools/lockstep-host/versus_report.py --manifest`（当前求解器的同名字段）。

## 怎么用

```bash
sts2 solve corpus/restored/roots/q003-o009-ironclad-decimillipede-elite.json --dop 4 --time-ms 5000
sts2 bench corpus/restored/roots --dop 4 --time-ms 5000 -o target/restored-bench.json
sts2 solve-host corpus/restored/host-requests/q003-o009-ironclad-decimillipede-elite.json -o target/resp.json
```

只用 `usable: true` 的根（Rust 内核能导入）。`Q001-Q02` 的玩家带了内容模组的遗物，v0.114.0 里换成了 `DEPRECATED_RELIC`，Rust 内核导入不了；两场带 `PreserveResources` 偷窃策略的对局（`Q008-O034`、`Q010-O042`）上游设计上交给 C#，没有宿主请求。

## 参照表怎么跑

参照表的 Rust 候选不是用 `roots/` 跑的：`roots/` 是旧导出格式，没有 `actIndex/mapCol/mapRow`，导入后幕序号为 0，第 3 幕的首领与精英结局会和游戏里不同（`docs/CSHARP-TEACHER-2026-11-30.md` 第 3 节）。改用 `python3 -I tools/batch_bench.py prepare-host -o target/ref2/hostroots` 把 `host-requests/` 转成带这三个键的根文件（`sts2` 的根状态导入会还原它们；`isNonFinalAct3Boss` 为 true 的 6 根另写旁置策略），再用 `batch_bench.py run --host-roots …` 批跑（核对过两根：与 `solve-host` 同策略不限时的展开节点数相同）。`q001-q02` 导入失败（`DEPRECATED_RELIC`），没有宿主请求的 `Q008-O034`、`Q010-O042` 不在参照表里。用 `roots/` 的旧结果与这张表不可直接比。

## 重新生成

需要本机游戏 v0.114.0、上游模组构建产物（`docs/UPSTREAM-HOST-ON-MAC.md`）、`target/release/sts2`。命令见 `tools/lockstep-host/README.md` 的「恢复社区对局包」一节；三步：`tools/restore_bundles.py extract` 解包去重 → `run.sh ... --restore-bundle` 恢复导出 → `tools/restore_bundles.py report / import-check / manifest` 核对并写本目录。
