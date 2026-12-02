# 集成 dec02：三个分支 + 设计方代码审计的修复（2026-12-02）

分支 `integration/dec02`，从 `integration/night-1202`（d346fd7）分出。没有动 main、没有推送。全部是离线外壳 + 内核的结果，**没有实机或联机验证**。同机另有两个任务在跑外壳（3~7 个进程），耗时数字只当量级。

## 1. 合并次序与冲突

| 次序 | 源分支（末尾提交） | 合并提交 | 冲突与处理 |
|---|---|---|---|
| 1 | `fix/shell-silent-exit`（85631be） | 806d73e | `docs/README.md`（cloud-collect 一行两边描述不同：留 night-1202 的较新描述 + 新增 shell-silent-exit 一行）、`docs/known-issues.md`（两边各在末尾加一条：两条都留） |
| 2 | `python/shell-recycle`（e5e4196） | ce02f9b | `python/laplace/collect/shard.py`：night-1202 的束搜索任务（`--beam-workers`、`run_beam_attempt`）与本分支的 `--recycle-shells-every` 两边都留；束搜索任务每局本来就是一个新子进程，换新参数只作用于 heuristic 任务 |
| 3 | `python/rollout-score-v1`（88a5a99） | c25680c | 无 |

没有并入 `python/macro-beam-v01`、`python/macro-beam-v02`、`python/act3-first-boss-handoff`（最后这个由第 A 条外壳侧的修法取代）。

## 2. 设计方审计（`gemini-reply-q8-code-review.md`）逐条核实

| 条 | 结论 | 核实依据 | 处理 / 提交 |
|---|---|---|---|
| P0-1 第三幕第一只首领漏传 `isNonFinalAct3Boss` | **成立** | 外壳走常驻句柄（`resident.rs`），请求顶层没有这个键，只能放在策略里：`SearchPolicy.is_non_final_act3_boss`（`sts2-search/src/lib.rs`，camelCase `isNonFinalAct3Boss`），缺省 false；`eval.rs` 在首领房、`act_index ≥ 2`、该键为假时按 `RunEnding` 定价。全仓库外壳侧没有一处设它。原版模组 `upstream/CombatSolver/src/Runtime/SolverController.cs:4107` 按 `ActEndingBossPolicy.ResolveHpRelief` 填 | 第 A 条，2d1624b |
| P0-2(1) 常驻句柄不设保留上限、从不 Trim | **成立** | `ShellProgram` 建句柄传 `null` → `retain_node_limit = None`；`Bridge.Trim()` 全进程无调用。`maxPooledResourceSets` 缺省本来就是 1（不是无限池），所以长的是「那一套资源块随最大一次求解长大后不缩」。「云机 OOM 的根因」这一说法本次没有证实（本机这批束搜索每个外壳峰值只有 0.3~0.5 GB） | 第 B 条，8e5c2f1 |
| P0-2(2) `Timings` 跨 restore 累积 | **成立，量很小** | 只在 `Reset` 清；每次计时一个 double，束搜索一局几千次 → 几十 KB 级 | 改成（次数, 总和）汇总，8e5c2f1 |
| P0-2(2) `ShellScreens` 静态引用 | **部分成立** | 三个静态字段只在下一次打开界面时被覆盖，确实会钉住上一局的一份 `CardModel → RunState` 对象图；但只有最近一份，不随局数累积 | CleanUpRun 与恢复快照时置空，8e5c2f1 |
| P0-2(2) 不带 slot 的 `snapshot` 堆积 | **理论成立，实际不触发** | `python/` 里所有 `snapshot` 调用都给了 `slot`（束搜索 `r0` / `leaf`、续跑 `base`、探针 `m0` / `m1` / `x`），同名槽位覆盖 | 不改 |
| P1-1(1) `restore` 不清 `_peeksSinceStep` | **成立** | `case "restore"` 没有清；`expand.py` 在地图上 peek 后直接 restore 下一条分支 | 第 C 条，a8369d3 |
| P1-1(2) 日志流开着就被 `os.replace` | **成立** | `trajectory_replay` 改名时外壳的 `StreamWriter` 仍开着（句柄跟着改名后的文件走）；同一外壳之后 `reset` 时把尾记写进改名后的文件，`restore data` 走下一局时新记录也写进去 | 第 C 条，a8369d3 |
| P1-2 `dedup_log_files` 按文件名撞掉 `best_trajectory.combat.jsonl` | **部分成立** | 集成分支上 `beam-data-integration` 已经改成：可认出的束搜索一局目录（有 `layers.jsonl` 或 `summary.json`）里的 `combats.jsonl` / `best_trajectory.combat.jsonl` 不按文件名去重。残留：不在这种目录里的通用文件名（例如只拷了日志、或目录没写完）仍按文件名合并 | 第 F 条，94b457a |
| P1-2 每簇上限不分来源 | **成立** | `split_and_weight` 每簇一个 `K_MAX=4`，束搜索兄弟分支与贪心共用。设计方说的「挤掉 2,243 条贪心」这个数没有复核 | 第 F 条，94b457a |
| P2-1 `restore` 不还原 `StepNo` | **成立** | `restore` 沿用进程累计的 `_d.StepNo` | 第 D 条，29852b1 + a8369d3 |
| P2-2 战斗日志缺敌人残血与回合数 | **成立** | 只有我方数值 | 第 E 条，c5ec634 |
| P2-3 手写单卡评分不认角色机制 | 按要求不做 | — | — |

### 2.1 追加核实（归在 A）：前两幕首领的生命折算是否与原版一致

结论：**一致，内核定价本来就对，不改。**

- 原版 `ActEndingBossPolicy.ResolveHpRelief`：首领房且 `CurrentActIndex < Acts.Count - 1` → `ActClearHeal`；只依赖房型与幕序号，**不看进阶、遗物、修正，也不读实际回血比例**（注释写死「清前两幕回 80% 已损生命」）。`ResolveStrategicHpRelief` 再按设置 `ActTransitionBossHpStrategy`（缺省 `ProgressionFirst`，`SolverSettings.cs:111`）决定是否降成 `None`。生命权重：原版 `HotRouteQuality.cs:673-679` 是 100 / **35** / 20，内核 `pricing.rs` `HpWeightTable::default` 同为 100 / 35 / 20；药水与持久值的「×5」折算两边也相同（`RawHpRequiredForPersistentValue` ↔ `eval.rs:785`）。
- 内核：`eval.rs:2317` 首领房且 `act_index < 2` → `ActClearHeal`（标准 / 恐惧都是 3 幕，与原版条件等价）；`act_transition_boss_hp_strategy` 缺省 `ProgressionFirst`（`eval.rs:87`），`prod-boss` / `prod` / `fast-normal` 三个策略文件都没覆盖。外壳传的输入只有 `liveState.roomType` 与根里的 `actIndex`（`CaptureHostMetadata`），两者都对。
- 游戏侧（v0.114.0 反编译 `AncientEventModel.BeforeEventStarted`）：进第 2、3 幕时的先古之民事件开头回血 `MaxHp - CurrentHp`，有进阶 `WearyTraveler`（进阶 2）时乘 0.8，经 `CreatureCmd.Heal`（没有修改回血量的钩子）。进阶 10 = **回已损生命的 80%**。
- 已有数据（`accept-beam-a10/beam4-{0,1}` 的 `best_trajectory.combat.jsonl`，按文件计，同一种子在两批里各算一次）：首领战后（`afterPostCombat`，含燃烧之血等战后回血）→ 下一幕第一场开战。

| 段 | 组 | 份数 | 首领战末生命比中位 | 下一幕首战开战生命比中位 | 增加中位 | 按「80% 已损」预期增加中位 | 实际 − 预期 中位 |
|---|---|---|---|---|---|---|---|
| 第 1 幕 → 第 2 幕 | 死亡局 | 85 | 0.47 | 0.89 | 32 | 32 | 0 |
| 第 1 幕 → 第 2 幕 | 通关局 | 62 | 0.31 | 0.86 | 35.5 | 37 | 0 |
| 第 2 幕 → 第 3 幕 | 死亡局 | 70 | 0.18 | 0.84 | 48 | 47.5 | 0 |
| 第 2 幕 → 第 3 幕 | 通关局 | 62 | 0.58 | 0.92 | 27 | 25.5 | 0 |

  279 份里 234 份与「战后生命 + 80% 已损（取整）」完全相同，261 份差在 ±2 以内；偏离大的（最多 +33）是幕首事件 / 遗物另有回血。
- 解读：判别实验说的「进第三幕时生命比例中位 0.33」应当是第二幕首领战后、先古之民回血之前的数（这里死亡局第二幕首领战末中位 0.18、通关局 0.58，方向一致）；回血之后两组都在 0.84~0.92。第二幕首领战按 35 定价、打得更狠，是原版同样的设计，不是外壳传错；它是否是好的权衡属于定价调参，不在本次范围。没有改代码，所以也没有另挑 3 局重跑。

## 3. 每条修复的做法

- **A**（2d1624b）：`ShellCombat.FightSegments` 合完策略 / 定价覆盖后，若 `IsNonFinalAct3Boss(room)` 为真且策略里没有这个键，填 `isNonFinalAct3Boss: true`。判定 = 首领房 && `CurrentActIndex ≥ 2` && 是最后一幕 && `Act.SecondBossEncounter` 存在且 id ≠ 当前遭遇（与 `ResolveHpRelief` 返回 `None` 的条件相同，再加内核只在 `actIndex ≥ 2` 区分这一条）。按遭遇判定，`debug_enter_room Boss` 也覆盖；外壳里所有 `solve_combat` 都经 `ShellFight`，一处改全覆盖。键在策略里，所以 `policy_sha` 随之变化（旧构建缓存的这类场次路线会被拒绝重解，不会被误用）。战斗日志 `is_non_final_act3_boss` / `is_non_final_act3_boss_auto`。
- **B**（8e5c2f1）：建句柄配置 `{"maxPooledResourceSets":1,"retainNodeLimit":30000}`（`resident.rs`：某次求解 `nodes_expanded > 30000` 时求解后 `trim`），`reset` 时再 `Trim`。`coordinator.rs` 写明每次取出资源都 `reset_for_new_solve`、取到哪套不影响结果；下面第 4.6 节逐项核对了结果相同。环境变量 `LAPLACE_SHELL_RESIDENT_CONFIG`（JSON / `none`）可改。
- **C**（a8369d3）：`restore` 清 `_peeksSinceStep`；`restore data` 恢复成角色 / 种子 / 模式 / 进阶不同的局时关旧日志；新命令 `close_logs`；`beam.trajectory_replay` 改名前调它（`check=False`，旧外壳照旧）。
- **D**（29852b1、a8369d3）：`RunSnapshot.StepNo`（导出 `stepNo`，`formatVersion` 仍为 1），`restore` 时有就还原，旧数据没有就沿用进程值。
- **E**（c5ec634）：`start_enemy_max_hp`、`end_enemies`、`end_enemy_hp`、`end_enemy_max_hp`、`end_enemy_hp_ratio`、`turns_played`；协议文档第 16 节。注意：死掉的敌人会被游戏移出，打赢时 `end_enemies` 通常为空；`end_enemy_hp_ratio` 可能大于 1（例如 TEST_SUBJECT_BOSS 换阶段后最大生命变大，实测 ACC-IRONCLAD-03 第 49 层 1.53）。
- **F**（94b457a）：`dedup_log_files` 的去重键 = 文件名 + 第一条记录的 `(run_id, seed, character, game_mode, ascension)`；`split_and_weight(per_source=True)` 缺省按来源（贪心 / 束搜索）各自 `K_MAX`。**缺省行为变了**：混了两种来源的簇最多留 8 条（原来 4 条），权重仍按实际留下的条数 m 算；要旧行为传 `per_source=False`。
- 自检 `python3 -m laplace.checks.restore_hygiene`（bf7cc52）：C / D / E 的协议级探针。

## 4. 验证（本工作副本现编；外壳运行全部经保护层，前后存档 5308 项 / mods 503 项 / 模组用户目录 75 项全部无差异；全程没有游戏本体进程）

### 4.1 构建

- `cargo build --release -j 3 -p sts2-ffi -p sts2-cli`：通过（已有的 unused 警告）。
- `dotnet build tools/laplace-host/LaplaceHost.csproj -c Release`：0 错误（2 个已有警告）；`tools/lockstep-host`：0 错误。
- **构建指纹 `79998197362a435d`**（`selfcheck.json`：外壳 dll sha256 `16afe007…`、动态库 `a24792b1…`）。

### 4.2 单元测试

| 项 | 结果 |
|---|---|
| Rust `cargo test --release -j 3 -p sts2-kernel -p sts2-content -p sts2-search -p sts2-ffi` | 33 组，**395 通过**、0 失败、1 忽略（night-1202 为 394；多的 1 个来自 `fix/shell-silent-exit`） |
| Python `PYTHONPATH=. python3 -m unittest discover -s tests` | 138 个 OK（跳过 35，缺 numpy / torch） |
| Python（带 numpy / torch 的解释器）同上 | 138 个 OK（0 跳过） |

### 4.3 C / D / E 的探针

`restore_hygiene`（IRONCLAD:HYG1 + SILENT:HYG2）8/8 通过：导出数据带 `stepNo`；peek 后 restore 步号回到快照那一步、下一步的轨迹记录 `peek_used=false`；多走 3 步再 restore 步号回到 k；战斗日志新字段齐全（`turns_played` 7、非首领 `is_non_final_act3_boss=false`）；`close_logs` 后尾记是 `end`、之后 step 文件大小不变；另开一局再 `restore data` 成第一局，第二局的日志被关（尾记 `end`、之后不再增长）；跨局导入后步号 = k+1（快照步号接着数）。句柄信息 `config` 为新配置、`trims` 2（两次 reset）。

### 4.4 上机自检 `tools/cloud/selfcheck.py --out target/cloud/selfcheck-dec02`

**通过，参考不需要改**：

- 战斗语料 64 根：64 胜、0 错、节点 4 859 161、v2 188 715、重放问题 0，与 `community-prod.json` **不同 0 处**（语料走 `sts2` 命令行，不经外壳，B 的句柄配置碰不到它）。
- 整局 2 局：CLOUDCHK1 IRONCLAD 第 28 层死于 EXOSKELETONS_WEAK（12 场、134 步）；CLOUDCHK2 SILENT 第 48 层死于 QUEEN_BOSS（18 场、209 步），与 `selfcheck-runs.json` 逐值相同。CLOUDCHK2 的第 48 层确实带上了 `is_non_final_act3_boss=true`，但这一战本来就是输（贪心局、求解器自称败局），换了定价仍在同一场输掉，比较的字段（胜负、幕、层、战斗数、步数、牌组、死因）都不变。所以**没有用 `--write-reference`**。

### 4.5 统一回归（照第十轮统一回归脚本，改指本工作副本、输出 `target/unified-dec02`、标签 `dec02-`）

| 项 | 本次 | night-1202 / main d655560 参考 | 相同 |
|---|---|---|---|
| 对拍五批 | 458 场（100+100+100+100+58）、11 588 步（3011+2263+2551+2609+1154）、**0 发散**、0 结局不符、0 跳过、0 选牌映射失败 | 458 场、11 588 步、0 发散 | 是 |
| 社区语料（生产配置） | 64 胜 0 负 0 错、v2 1887.15、节点 4 859 161 | 同 | 是 |
| 恢复语料 | 61 胜 0 负 1 错（`q001-q02-regent-queen-boss` 的 `DEPRECATED_RELIC`，预期内）、v2 1920.55、节点 4 942 752 | 同 | 是 |
| 老师路线回放 | 守门 387/387、恢复 61/61（跳过 3） | 同 | 是 |
| 路线放回真游戏 | 61/61 一致；高估 / 低估 / 实质分歧 / 现走≠自称 均 0；终局摘要八项各 61/61 | 同 | 是 |

内核这轮只多了 `fix/shell-silent-exit` 的自动出牌上限与 Pillage 兜底，这些对拍与语料场次都没走到上限，数字逐项不变。

### 4.6 第 A 条的效果：束搜索 `--beam 4 --workers 3`，标准模式进阶 10

`target/dec02/beamA`（5 局一批，673 s）；DEFECT-03 另跑在 `target/dec02/beamA3`（`--workers 2`）。v0 = `target/accept-beam-a10`（main 旧构建）里同一颗种子，数字取自 `handoff_48_49.json`。

| 种子 | 第 48 层（遭遇） | v0：48 层开战→战末生命，药水 持有-用掉 | 修复后 | v0：进 49 层生命 / 药水 / 结果 | 修复后 |
|---|---|---|---|---|---|
| NECROBINDER-01 | AEONGLASS | 84/93 → 2，4-3 | 84/93 → 7，4-4 | 2 / 1 瓶 / 死于 TEST_SUBJECT | 7 / 0 瓶 / **通关** |
| IRONCLAD-09 | AEONGLASS | 81/81 → 20，8-8 | 81/81 → 21，8-1 | 26 / 0 瓶 / 死 | 27 / 7 瓶 / **通关** |
| IRONCLAD-03 | QUEEN | 78/78 → 5，2-2 | 78/78 → 5，2-2 | 11 / 0 瓶 / 死 | 11 / 0 瓶 / 死（49 层残血比例 1.53，11 回合） |
| DEFECT-08 | TEST_SUBJECT | 119/119 → 59，4-1 | 119/119 → 59，4-0 | 60 / 3 瓶 / 死于 QUEEN | 60 / 4 瓶 / 死（49 层残血比例 0.65，6 回合） |
| DEFECT-13 | AEONGLASS | 79/81 → 22，2-1 | 79/81 → 29，2-0 | 47 / 1 瓶 / 死于 QUEEN | 54 / 2 瓶 / **通关** |
| DEFECT-03（补跑，不是衔接问题的那局） | QUEEN | 80/80 → 80，2-0 | 82/82 → 75，4-1 | 80 / 2 瓶 / 死于 AEONGLASS | 77 / 3 瓶 / **通关** |

- 题目要的 5 局：v0 全死在第 49 层，修复后 **3 / 5 通关**（另补跑的 DEFECT-03 也通关，但它的最大生命与药水在第 48 层之前就和 v0 不同，不能算到 A 头上）。
- 6 局的第 48 层全部带 `is_non_final_act3_boss=true`、第 49 层全部为 false。
- 修复后第 48 层的药水明显省着用（IRONCLAD-09 8 瓶只用 1 瓶，v0 全用光），生命多留 0~7 点；IRONCLAD-03 / DEFECT-08 第 48 层与 v0 完全一样。
- 不是只有第 48 层之后在变：束搜索最后选哪条分支取决于整条分支到底的分数，所以 IRONCLAD-09 的最终轨迹从第 46 层起、DEFECT-03 更早就与 v0 不同；v0 又是 main 的旧构建（没有 `select_mode=pause` 等），这些对照**不是同构建的 A/B**，只能说明「修复后在这几局上表现明显更好」，不是精确归因。

### 4.7 第 B 条的效果：同一局 `IRONCLAD:ACC-IRONCLAD-09`（束宽 4、3 个外壳），`top -l 1 -pid <pid> -stats mem` 每约 3~8 s 采一次

| | 外壳 1 峰值 / 局末 | 外壳 2 峰值 / 局末 | 外壳 3 峰值 / 局末 | 三进程合计峰值 | 墙钟 |
|---|---|---|---|---|---|
| 修复前（`LAPLACE_SHELL_RESIDENT_CONFIG=none`） | 485 / 474 MB | 346 / 340 MB | 521 / 521 MB | 1333 MB | 228 s |
| 修复后（缺省配置） | 414 / 207 MB | 312 / 307 MB | 290 / 290 MB | 910 MB | 125 s |

- 两次结果**逐项相同**：`runs.jsonl` 除计时外全部相同（通关、`best_hp` 8、125 场真解、196 次缓存命中、降级事件、分支编号），125 场战斗的节点数 / 掉血 / 战末数值、最终轨迹 27 场的根指纹与每段节点数、局外 239 个动作全部相同；与 `beamA` 批内同一局也逐项相同。
- 「修复前」只关掉了句柄配置（同一构建），`Timings` / `ShellScreens` 两处托管侧改动两次都在，量级很小。墙钟差是同机负载不同造成的，不说明 B 变快。这一局本身没有十几万节点的大求解，内存差距不大；长跑 / 大首领战下的封顶效果没测。

### 4.8 运行包

`tools/cloud/make_bundle.sh` 在 d635e4a（本文档之前的最后一个提交，之后只有本文档）上打出 `target/cloud/bundle-d635e4ad4e/`（src 138 MB、private 31 MB），8 s。离线 cargo 依赖 70/72（缺的 `wasi`、`zerocopy-derive` 两个只在别的平台用到，与以往相同）。没有上传。

## 5. 合入 main 之后要做的事

1. 每台机器（含云端）用新构建重跑 `tools/cloud/selfcheck.py` 拿新的通过标记（构建指纹 `79998197362a435d`）；参考数字不用改。
2. 用 `tools/cloud/make_bundle.sh` 重打运行包（外壳、内核都变了）。
3. 与旧数据不能直接比的：第三幕第一只首领的定价变了（`policy_sha` 也变，旧的 `cached_route` 对这类场次失效）；整局第 48 层之后的结果、通关率不能与旧批次直接比。`split_and_weight` 缺省按来源分别计上限，同一份数据重新切分得到的样本数 / 权重与旧报表不同（旧口径 `per_source=False`）。
4. 用依赖 `obs.step` 的策略（EpsilonExplore）的续跑，旧快照数据没有 `stepNo`，要用新构建重新导出快照才确定。

## 6. 没做完 / 没验证

- 没有实机、联机验证；云端（Linux）没跑。
- B 只在一局、3 个外壳上量过；「外壳涨到 1.5~8 GB」的场景没有复现，封顶对那种场景的效果没测。`retainNodeLimit` 30000 是照设计方建议取的，没有扫值；它会让大求解之后的下一次求解重新分配资源（时间代价没单独测）。
- A 只在 6 局上看；没有同构建、只差这一个开关的 A/B 批次。
- 外壳组装策略时还有几处原版宿主会填、外壳没填的请求字段（`host_wire.rs`：`priorBattleHpLost`、`potionRewardReplacementHpCredit`、`initialBrightestFlameMaxHpSpent`）。常驻句柄的 `SearchPolicy` 里有对应键、缺省 0；本次没有逐个核对它们在外壳场景下该不该填（尤其 `priorBattleHpLost` 在重解段、`potionRewardReplacementHpCredit` 在有药水奖励的战斗里），合入前值得看一眼。
