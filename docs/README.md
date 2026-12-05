# 文档索引

文档按类别放在六个子目录里，文件名一律小写、用短横线分词、不带日期（成文日期写在各文档的标题里，改动历史看 git）。在别处引用文档时写相对 `docs/` 的路径，例如 `plan/step1-plan.md`。

## 从这里开始

| 想知道 | 看 |
|---|---|
| 当前最新进展与「整局全知规划器」路线图 | [`plan/omniscient-planner-roadmap.md`](plan/omniscient-planner-roadmap.md) |
| 恐惧模式局外 PPO 试点、策略输入 v2~v4 与换次选重试 | [`plan/ppo-pilot.md`](plan/ppo-pilot.md)、[`plan/policy-inputs-v2.md`](plan/policy-inputs-v2.md)、[`plan/policy-retry.md`](plan/policy-retry.md) |
| 项目早期的内核交付与整局外壳协议 | [`plan/kernel-readiness-checklist.md`](plan/kernel-readiness-checklist.md)、[`plan/step1-plan.md`](plan/step1-plan.md)、[`host/protocol.md`](host/protocol.md) |
| 早期束搜索 v0、估值模型与策略头 v1 规格 | [`plan/macro-beam-v0-results.md`](plan/macro-beam-v0-results.md)、[`plan/laplace-oracle-v1-spec.md`](plan/laplace-oracle-v1-spec.md)、[`plan/policy-head-v1.md`](plan/policy-head-v1.md)、[`plan/route-search-first.md`](plan/route-search-first.md) |
| 命令行怎么用 | [`reference/cli.md`](reference/cli.md) |
| 从别的进程调用求解器 | [`reference/ffi-resident-handle.md`](reference/ffi-resident-handle.md)、[`reference/resource-pricing.md`](reference/resource-pricing.md) |
| 还有哪些已知的问题 | [`known-issues.md`](known-issues.md) |

## `plan/` 计划与约定

各阶段的清单、约定、设计方案与外部评审记录。

| 文档 | 内容 |
|---|---|
| [`plan/omniscient-planner-roadmap.md`](plan/omniscient-planner-roadmap.md) | **当前总路线图**：已合入 / 进行中 / 未开始总览、策略头接入束搜索、三级早停漏斗、三臂对比设计与全知规划器排序 |
| [`plan/ppo-pilot.md`](plan/ppo-pilot.md) | 恐惧模式故障机器人局外 PPO 试点：回报定义、超参演进、第 0~46 轮逐轮实测、`r046` 重评与退火进展、第三幕首领探针、停止标准与口径限制 |
| [`plan/policy-inputs-v2.md`](plan/policy-inputs-v2.md) | 策略头输入 v2（`feat_ver = 2`）：事件选项内容、选路 11 维下游走法、精英旁路、零初始化升级与置零消融工具 |
| [`plan/policy-retry.md`](plan/policy-retry.md) | 换次选重试（有限偏离搜索 `policy_retry`）：地图快照分叉机制、`r009` / `r012` 两次百种实测与待补项 |
| [`plan/policy-head-v1.md`](plan/policy-head-v1.md) | 局外动作策略头 v1（阶段 A 离线热启动）结构、损失与接入束搜索先验接口 |
| [`plan/policy-head-data.md`](plan/policy-head-data.md) | 局外动作策略头的数据抽取与规范化动作格式 |
| [`plan/kernel-readiness-checklist.md`](plan/kernel-readiness-checklist.md) | 内核就绪清单 |
| [`plan/interface-decisions.md`](plan/interface-decisions.md) | 整局系统（LaplaceSpire）对内核接口的六项约定 |
| [`plan/step1-plan.md`](plan/step1-plan.md) | Step 1（外壳与内核贯通）的约定 |
| [`plan/step2-design.md`](plan/step2-design.md) | Step 2 设计方案（局外模型、战斗代理模型、动态定价） |
| [`plan/route-search-first.md`](plan/route-search-first.md) | 路线调整：先做不带神经网络的整局束搜索、再训练模型；各阶段的止损线 |
| [`plan/route-followup-2.md`](plan/route-followup-2.md) | 第二次路线协商：数据计划、代理模型曲线、局外标签 |
| [`plan/route-followup-3.md`](plan/route-followup-3.md) | 第三次路线协商：续跑标签、束搜索 v0.1、数据次序 |
| [`plan/route-followup-4.md`](plan/route-followup-4.md) | 第四次路线协商：判别实验结果、续跑打分 v1.1 与双策略融合、束搜索 v0.2 |
| [`plan/route-followup-5.md`](plan/route-followup-5.md) | 第五次路线协商：代理模型加束搜索数据后的读数、v0.1 与 v0 打平、续跑权重修正 |
| [`plan/route-followup-6.md`](plan/route-followup-6.md) | 第六次路线协商：外部参考之后的差距读法与故障机器人单角色攻坚路线调整 |
| [`plan/laplace-oracle-v1-spec.md`](plan/laplace-oracle-v1-spec.md) | 规格 3：局外规划模型 `laplace-oracle v1` 与神经引导 `macro-beam v1`（实现与 v1.1/v1.2 记录在分支 `python/laplace-oracle-v1`） |
| [`plan/macro-beam-v0-spec.md`](plan/macro-beam-v0-spec.md) | 整局束搜索 v0 的规格：束节点与层推进、各界面的分支白名单、粗估值与小生境配额、预算、输出格式、验收 |
| [`plan/combat-oracle-v1-spec.md`](plan/combat-oracle-v1-spec.md) | 战斗代理模型 v1 的规格：日志到张量的映射、词表、切分、模型结构与损失、流程冒烟、评测报表、推理接口 |
| [`plan/combat-oracle-v1-impl.md`](plan/combat-oracle-v1-impl.md) | 战斗代理模型 v1 的实现：怎么跑、与规格的差异、第 8 节核对结论、流程冒烟数字、希望日志补的字段、束搜索数据的接入（去重 / 切分 / 降权 / 按来源统计，第 10 节） |
| [`plan/macro-beam-v0-results.md`](plan/macro-beam-v0-results.md) | 整局束搜索 v0 的实现与结果：与规格对照、四种启发式对比、确定性核对、局外策略与选牌分叉对照开关（`--card-fork-top` / `--card-fork-keep-skip` 等） |
| [`plan/counterfactual-rollouts-v0.md`](plan/counterfactual-rollouts-v0.md) | 续跑对比 v0：从束搜索快照出发把关键决策点的每个选项各续跑一次、导出成对标签；抽样规则、打分、分化判定、输出格式、第一批实跑数字（分化比例、耗时、确定性） |
| [`plan/integration-night-1202.md`](plan/integration-night-1202.md) | 集成预演 night-1202：内核回合结束分段、外壳第二轮、续跑对比、束搜索数据接入四个分支合到一起的完整验证与合入后要做的事 |
| [`plan/integration-dec02.md`](plan/integration-dec02.md) | 集成 dec02：代码审计各条核实与修复（第 48 层双首领判定、常驻内存上限、restore 步号与 peek 清理、战斗日志补齐、数据管线去重与分簇）的完整验证 |
| [`plan/step2-followup.md`](plan/step2-followup.md) | Step 2 方案的补充：恐惧模式下的调整、启发式规则、前瞻打分与规划器预算 |
| [`plan/step2-m0-heuristics.md`](plan/step2-m0-heuristics.md) | Step 2 · M0：四种启发式局外策略的实现与进阶 10 基线 |
| [`plan/kernel-readiness-audit.md`](plan/kernel-readiness-audit.md) | 作为整局系统「战斗内脏」的就绪度审计 |
| [`plan/external-review-round3.md`](plan/external-review-round3.md) | 第三轮外部评审与据此做的决定 |
| [`plan/external-review-round4.md`](plan/external-review-round4.md) | 第四轮外部评审与据此做的决定 |

## `reference/` 使用与接口

命令行、进程内接口、定价结构、终局摘要等长期有效的参考。

| 文档 | 内容 |
|---|---|
| [`reference/cli.md`](reference/cli.md) | CLI 与场景格式参考（`sts2-cli`） |
| [`reference/ffi-resident-handle.md`](reference/ffi-resident-handle.md) | 常驻句柄入口（`sts2-ffi`）调用说明 |
| [`reference/resource-pricing.md`](reference/resource-pricing.md) | 跨战资源定价收拢成 `ResourcePricing` |
| [`reference/terminal-summary.md`](reference/terminal-summary.md) | 终局摘要与进战完整性 |
| [`reference/fast-preset.md`](reference/fast-preset.md) | 普通战极速档扫描 |
| [`reference/upstream-host-on-mac.md`](reference/upstream-host-on-mac.md) | 上游离线宿主在本机（Apple Silicon macOS）上的构建与运行 |
| [`reference/examples/`](reference/examples/) | 策略、定价与静态目录的示例文件 |

## `host/` 整局外壳

离线加载真游戏、由真游戏代码执行局外流程的外壳：协议、摸底、冒烟与保真度审计。

| 文档 | 内容 |
|---|---|
| [`host/protocol.md`](host/protocol.md) | 整局外壳（Step 1 正式外壳） |
| [`host/inprocess.md`](host/inprocess.md) | 整局外壳第一块：进程内求解 + 进程内回放 |
| [`host/spike.md`](host/spike.md) | 整局外壳可行性摸底：离线宿主走局外流程与房间边界存取 |
| [`host/run-smoke.md`](host/run-smoke.md) | 整局冒烟：外壳跑完整一局、内核对拍与战斗语料 |
| [`host/offline-run-fidelity-audit.md`](host/offline-run-fidelity-audit.md) | 离线整局与正式游戏的保真度审计（v0.114.0，2026-12-01） |
| [`host/dread-mode-audit.md`](host/dread-mode-audit.md) | 恐惧模式（Dread）只读审计 |
| [`host/event-sweep.md`](host/event-sweep.md) | 事件逐项走查：全部事件每个选项各走一遍，找抛错、卡住、坏状态与跨 `reset` 泄漏 |
| [`host/cloud-collect.md`](host/cloud-collect.md) | 搬到租用的 Linux 机器上批量采数据：可行性、最小文件清单、打包、上机自检、分片驱动与吞吐估算、束搜索任务与直接调用目录的校验（7.4） |
| [`host/shell-silent-exit.md`](host/shell-silent-exit.md) | 整局外壳「静默退出」排查：内核死循环吃光内存被系统杀掉、批跑不再因外壳死掉丢局（2026-12-02） |

## `fidelity/` 规则保真

内核与真游戏逐步对拍、路线回放、各轮规则修复与专项审计。

| 文档 | 内容 |
|---|---|
| [`fidelity/lockstep.md`](fidelity/lockstep.md) | Rust 内核 vs 真游戏锁步对拍：第一批结果 |
| [`fidelity/lockstep-coverage.md`](fidelity/lockstep-coverage.md) | 锁步对拍扩大到千场：实体覆盖率与新发现的规则差异 |
| [`fidelity/replay-in-game.md`](fidelity/replay-in-game.md) | 把 Rust 路线放回真游戏回放 |
| [`fidelity/bundle-restore-probe.md`](fidelity/bundle-restore-probe.md) | 社区对局包能否在 v0.114.0 上忠实恢复：可行性探查 |
| [`fidelity/capture-gaps-and-private-fields.md`](fidelity/capture-gaps-and-private-fields.md) | 锁步对拍：抓取缺口补齐与私有字段差异逐类核实 |
| [`fidelity/combat-ending-audit.md`](fidelity/combat-ending-audit.md) | 「战斗正在结束」之后的命令与钩子：原版规则与 Rust 逐处对照 |
| [`fidelity/fork-fixes-round1.md`](fidelity/fork-fixes-round1.md) | 分叉后第一轮修复：KNOWN-ISSUES 的 9 条 |
| [`fidelity/fork-fixes-round2.md`](fidelity/fork-fixes-round2.md) | 分叉后第二轮修复：自动出牌选择、伤害结果、状态导出 |
| [`fidelity/fork-fixes-round3.md`](fidelity/fork-fixes-round3.md) | 分叉后第三轮修复：C# 老师路线暴露的内核问题与搜索时限 |
| [`fidelity/fork-fixes-round4.md`](fidelity/fork-fixes-round4.md) | 分叉后第四轮修复：千场对拍确认的内核问题、未归因项定位、转译审计 4 条 |
| [`fidelity/fork-fixes-round5.md`](fidelity/fork-fixes-round5.md) | 分叉后第五轮修复：未分层私有字段差异分诊与 5 条遗留规则问题 |
| [`fidelity/fork-fixes-round6.md`](fidelity/fork-fixes-round6.md) | 分叉后第六轮修复：已知问题清单里规则侧剩下的 6 条 |
| [`fidelity/fork-fixes-round7.md`](fidelity/fork-fixes-round7.md) | 分叉后第七轮修复：对拍器查出的 4 个规则错、Jackpot 终局一例与清单余项 |
| [`fidelity/fork-fixes-round8.md`](fidelity/fork-fixes-round8.md) | 第八轮规则修复：整局冒烟的 5 类对不上与「战斗正在结束」审计 |
| [`fidelity/fork-fixes-round9.md`](fidelity/fork-fixes-round9.md) | 第九轮规则修复：整局正式验收的 4 类对不上（余烬降级、Simpleton 随机数、外壳选牌次序、事件战特殊卡牌奖励） |
| [`fidelity/outer-unwind-frame.md`](fidelity/outer-unwind-frame.md) | 回合结束 / 敌方回合途中留下的待选项：`unsupported_outer_unwind_frame` 的定位与修复 |
| [`fidelity/hooks-audit.md`](fidelity/hooks-audit.md) | 战斗钩子覆盖对照审计 |
| [`fidelity/lockstep-freerun.md`](fidelity/lockstep-freerun.md) | 锁步对拍：连走模式与 A/B/C/G 四类差异的定性 |
| [`fidelity/lockstep-pick-mapping.md`](fidelity/lockstep-pick-mapping.md) | 锁步对拍器：选牌按身份映射 |
| [`fidelity/numbers-audit.md`](fidelity/numbers-audit.md) | 写死数值对照审计 |
| [`fidelity/relic-coverage.md`](fidelity/relic-coverage.md) | 遗物效果触发覆盖：每件战斗内遗物的效果真正被触发并与真游戏比对 |
| [`fidelity/snapshot-fidelity.md`](fidelity/snapshot-fidelity.md) | 状态导出 → 再导入的保真度 |
| [`fidelity/source-fingerprint.md`](fidelity/source-fingerprint.md) | 原版源码指纹 |
| [`fidelity/transpile-all-cards.md`](fidelity/transpile-all-cards.md) | 转译审计扩到全部卡牌 |
| [`fidelity/transpile-pilot.md`](fidelity/transpile-pilot.md) | 规则转译小样 |
| [`fidelity/versus-rejects.md`](fidelity/versus-rejects.md) | 求解器对比里 Rust 未被采纳的场：定位、真游戏裁决与偷窃遭遇 |
| [`fidelity/lockstep-coverage-uncovered.json`](fidelity/lockstep-coverage-uncovered.json) | 对拍从未触发的内容清单（工具生成的数据） |
| [`fidelity/relic-catalog.json`](fidelity/relic-catalog.json) | 遗物目录（工具生成的数据，供覆盖统计用） |

## `search/` 搜索

搜索算法的改动、实验、性能剖析与确定性。

| 文档 | 内容 |
|---|---|
| [`search/adaptive-tiers-fix.md`](search/adaptive-tiers-fix.md) | 自适应分级修复：去掉「只认 96 / 150000」的断崖，多给的预算用上 |
| [`search/bound-pruning.md`](search/bound-pruning.md) | 现任解剪枝（「不可能更好就剪掉」）：机制、实测与余地 |
| [`search/divergence-audit.md`](search/divergence-audit.md) | 关键分歧步审计 |
| [`search/dop-determinism.md`](search/dop-determinism.md) | 并行度大于 1 的求解结果确定化 |
| [`search/eval-inventory.md`](search/eval-inventory.md) | 搜索层手写特判清单与消融方案 |
| [`search/eval-single-point.md`](search/eval-single-point.md) | 节点打分的单点对照：与上游现行 C# 的五处结构差异 |
| [`search/inturn-experiments.md`](search/inturn-experiments.md) | 回合内束截断实验：E0 诊断、E1 排列克隆上限、E2 主分数保底、E3 零药桶 |
| [`search/inturn-truncation-design.md`](search/inturn-truncation-design.md) | 回合内束截断：读码分析与实验设计 |
| [`search/lost-roots.md`](search/lost-roots.md) | 「C# 能赢、Rust 全输」三根的丢路审计与修复 |
| [`search/metric-refine-potion.md`](search/metric-refine-potion.md) | 质量口径对齐、逐回合重解与药水边际价值 |
| [`search/node-cap-analysis.md`](search/node-cap-analysis.md) | 节点上限越大、结果反而越差：原因与改法 |
| [`search/parallel-refine.md`](search/parallel-refine.md) | 并行重解：守时间预算的一等功能、游戏内入口默认带上、多开局候选 |
| [`search/policy-lab.md`](search/policy-lab.md) | 策略实验台：默认关闭的搜索选项实测 |
| [`search/potion-option-value.md`](search/potion-option-value.md) | 药水的留存价值：一个小模型 |
| [`search/profile-queen.md`](search/profile-queen.md) | 发布版构建与 CPU 剖析 |
| [`search/profile-real.md`](search/profile-real.md) | 真实场景 CPU 剖析 |
| [`search/search-truncation.md`](search/search-truncation.md) | 搜索里与上界无关的截断：各值多少 |
| [`search/slow-node-tail.md`](search/slow-node-tail.md) | 少数战斗求解特别慢：每节点慢在选择分支的展开与探针（储君为何突出） |
| [`search/speed-ceiling-experiments.md`](search/speed-ceiling-experiments.md) | 单场求解能不能降一个数量级：三组天花板实验 |

## `eval/` 评测与语料

语料、参照表、噪声底、与原版求解器的对比。

| 文档 | 内容 |
|---|---|
| [`eval/reference-table-v3.md`](eval/reference-table-v3.md) | 参照表 V3：三份语料重建、节点上限曲线与主指标基线 |
| [`eval/gatekeeper-yardstick.md`](eval/gatekeeper-yardstick.md) | 守门语料筛选、划分与扩容量尺的工具准备 |
| [`eval/noise-floor.md`](eval/noise-floor.md) | 噪声底：同一配置做无关扰动时调试集分数波动多少，以及以后实验的统一判定规则 |
| [`eval/corpus-community.md`](eval/corpus-community.md) | 社区真实阵容语料：转换与三档批跑 |
| [`eval/csharp-teacher.md`](eval/csharp-teacher.md) | 以 C# 求解器为老师：Rust 在哪一步、哪类决策上没走出同样好的路线 |
| [`eval/gatekeeper-teacher.md`](eval/gatekeeper-teacher.md) | 守门语料的 C# 老师路线，与 Rust 在普通战上落后的原因 |
| [`eval/near-death-set.md`](eval/near-death-set.md) | 濒死局：人为压低开战生命构造「能赢但常规搜索输」的根 |
| [`eval/reference-table-v1.md`](eval/reference-table-v1.md) | 社区语料「已知最好结果」参照表与束宽扫描 |
| [`eval/reference-table-v2.md`](eval/reference-table-v2.md) | 参照表重建 v2、并行不可复现与药水定价 |
| [`eval/restored-corpus.md`](eval/restored-corpus.md) | 社区对局包忠实恢复成原局，及原局上的 C# vs Rust 求解器对比 |
| [`eval/timed-versus.md`](eval/timed-versus.md) | 同时间对比的测量工具 |
| [`eval/versus.md`](eval/versus.md) | 原版 C# 求解器 vs Rust 求解器：同局面、同时间预算的路线质量对比 |

## 顶层

| 文档 | 内容 |
|---|---|
| [`known-issues.md`](known-issues.md) | 已知问题清单：未修复的、已修复的、接口约定上的 |
