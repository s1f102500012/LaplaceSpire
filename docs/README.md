# 文档索引

文档按类别放在六个子目录里，文件名一律小写、用短横线分词、不带日期（成文或更新日期写在各文档标题里，改动历史见 git）。跨文档引用使用相对 `docs/` 的路径，例如 `plan/ppo-pilot.md`。

## 从这里开始

| 想知道 | 看 |
|---|---|
| 当前总进展与「整局全知规划器」路线图 | [`plan/omniscient-planner-roadmap.md`](plan/omniscient-planner-roadmap.md) |
| 恐惧模式局外 PPO 训练、策略输入 v2~v4 与换次选重试 | [`plan/ppo-pilot.md`](plan/ppo-pilot.md)、[`plan/policy-inputs-v2.md`](plan/policy-inputs-v2.md)、[`plan/policy-retry.md`](plan/policy-retry.md) |
| 离线无头外壳协议与命令行 / 常驻句柄接口 | [`host/protocol.md`](host/protocol.md)、[`reference/cli.md`](reference/cli.md)、[`reference/ffi-resident-handle.md`](reference/ffi-resident-handle.md) |
| 跨战资源定价与极速档参数 | [`reference/resource-pricing.md`](reference/resource-pricing.md)、[`reference/fast-preset.md`](reference/fast-preset.md) |
| 当前已知问题与未修复项 | [`known-issues.md`](known-issues.md) |

## `plan/` 计划与方案

### 当前主线文档

反映 `main` 当前架构与最新实测的主线文档：

| 文档 | 内容 |
|---|---|
| [`plan/omniscient-planner-roadmap.md`](plan/omniscient-planner-roadmap.md) | **当前总路线图**：各模块落位、三级早停漏斗与 Step 3 后续排序 |
| [`plan/ppo-pilot.md`](plan/ppo-pilot.md) | 恐惧模式故障机器人局外 PPO：阶段演进、里程碑与逐轮实测（`r00`~`r47`）、诊断实验与口径限制 |
| [`plan/policy-inputs-v2.md`](plan/policy-inputs-v2.md) | 策略头输入 v2（`feat_ver = 2`）：事件选项、11 维下游走法、精英旁路与置零消融工具 |
| [`plan/policy-retry.md`](plan/policy-retry.md) | 换次选重试（有限偏离搜索 `policy_retry`）：地图快照分叉与 `r009` / `r012` / `r033` 三次百种实测 |
| [`plan/policy-head-v1.md`](plan/policy-head-v1.md) | 局外动作策略头 v1（热启动底座）结构、损失与束搜索先验接口 |
| [`plan/macro-beam-v0-results.md`](plan/macro-beam-v0-results.md) | 整局束搜索 v0 的实现、启发式对照、确定性与分叉开关 |

### 早期方案与阶段记录归档

以下为项目早期（内核交付、外壳接入、束搜索 v0、代理模型与历史路线协商）的过程文档，留作背景参考：

| 文档 | 内容 |
|---|---|
| [`plan/kernel-readiness-checklist.md`](plan/kernel-readiness-checklist.md) | 内核就绪清单 |
| [`plan/kernel-readiness-audit.md`](plan/kernel-readiness-audit.md) | 内核作为整局系统「战斗内脏」的就绪度审计 |
| [`plan/interface-decisions.md`](plan/interface-decisions.md) | 整局系统对内核接口的六项约定 |
| [`plan/step1-plan.md`](plan/step1-plan.md) | Step 1（外壳与内核贯通）的约定 |
| [`plan/step2-design.md`](plan/step2-design.md) | Step 2 早期设计方案（局外模型、战斗代理模型、动态定价） |
| [`plan/step2-followup.md`](plan/step2-followup.md) | Step 2 补充：恐惧模式调整、启发式规则与预算 |
| [`plan/step2-m0-heuristics.md`](plan/step2-m0-heuristics.md) | Step 2 · M0：四种启发式局外策略与进阶 10 基线 |
| [`plan/policy-head-data.md`](plan/policy-head-data.md) | 局外动作策略头的数据抽取与规范化动作格式 |
| [`plan/macro-beam-v0-spec.md`](plan/macro-beam-v0-spec.md) | 整局束搜索 v0 规格 |
| [`plan/laplace-oracle-v1-spec.md`](plan/laplace-oracle-v1-spec.md) | 局外估值模型 `laplace-oracle v1` 与 `macro-beam v1` 规格 |
| [`plan/combat-oracle-v1-spec.md`](plan/combat-oracle-v1-spec.md) | 战斗代理模型 v1 规格 |
| [`plan/combat-oracle-v1-impl.md`](plan/combat-oracle-v1-impl.md) | 战斗代理模型 v1 实现与束搜索数据接入 |
| [`plan/counterfactual-rollouts-v0.md`](plan/counterfactual-rollouts-v0.md) | 续跑对比 v0：快照分叉成对标签抽取与实跑记录 |
| [`plan/route-search-first.md`](plan/route-search-first.md) | 路线调整：先做无神经网络束搜索、再训练模型与各阶段止损线 |
| [`plan/route-followup-2.md`](plan/route-followup-2.md) | 第二次路线协商：数据计划、代理模型曲线、局外标签 |
| [`plan/route-followup-3.md`](plan/route-followup-3.md) | 第三次路线协商：续跑标签、束搜索 v0.1、数据次序 |
| [`plan/route-followup-4.md`](plan/route-followup-4.md) | 第四次路线协商：判别实验、续跑打分 v1.1 与束搜索 v0.2 |
| [`plan/route-followup-5.md`](plan/route-followup-5.md) | 第五次路线协商：代理模型并入束搜索数据与权重修正 |
| [`plan/route-followup-6.md`](plan/route-followup-6.md) | 第六次路线协商：故障机器人单角色攻坚路线调整 |
| [`plan/external-review-round3.md`](plan/external-review-round3.md) | 第三轮外部评审与决策记录 |
| [`plan/external-review-round4.md`](plan/external-review-round4.md) | 第四轮外部评审与决策记录 |
| [`plan/integration-night-1202.md`](plan/integration-night-1202.md) | 集成预演 night-1202 验证记录 |
| [`plan/integration-dec02.md`](plan/integration-dec02.md) | 集成 dec02 代码审计修复与验证记录 |

## `reference/` 使用与接口

命令行、进程内接口、定价结构、终局摘要等长期有效的参考。

| 文档 | 内容 |
|---|---|
| [`reference/cli.md`](reference/cli.md) | CLI 与场景格式参考（`sts2-cli`） |
| [`reference/ffi-resident-handle.md`](reference/ffi-resident-handle.md) | 常驻句柄入口（`sts2-ffi`）调用说明 |
| [`reference/resource-pricing.md`](reference/resource-pricing.md) | 跨战资源定价结构 `ResourcePricing` |
| [`reference/terminal-summary.md`](reference/terminal-summary.md) | 终局摘要与进战完整性 |
| [`reference/fast-preset.md`](reference/fast-preset.md) | 普通战极速档扫描 |
| [`reference/upstream-host-on-mac.md`](reference/upstream-host-on-mac.md) | 上游离线宿主在 Apple Silicon macOS 上的构建与运行 |
| [`reference/examples/`](reference/examples/) | 策略、定价与静态目录示例文件 |

## `host/` 整局外壳

离线加载真游戏、由真游戏代码执行局外流程的外壳：协议、摸底、冒烟与保真度审计。

| 文档 | 内容 |
|---|---|
| [`host/protocol.md`](host/protocol.md) | 整局外壳协议（Step 1 正式外壳） |
| [`host/inprocess.md`](host/inprocess.md) | 进程内求解 + 进程内回放 |
| [`host/spike.md`](host/spike.md) | 整局外壳可行性摸底与房间边界存取 |
| [`host/run-smoke.md`](host/run-smoke.md) | 整局冒烟：外壳跑完整一局、内核对拍与战斗语料 |
| [`host/offline-run-fidelity-audit.md`](host/offline-run-fidelity-audit.md) | 离线整局与正式游戏的保真度审计（v0.114.0） |
| [`host/dread-mode-audit.md`](host/dread-mode-audit.md) | 恐惧模式（Dread）只读审计 |
| [`host/event-sweep.md`](host/event-sweep.md) | 事件逐项走查：全事件各选项异常与跨 `reset` 泄漏排查 |
| [`host/cloud-collect.md`](host/cloud-collect.md) | Linux 批量采样环境清单、分片驱动与校验 |
| [`host/shell-silent-exit.md`](host/shell-silent-exit.md) | 整局外壳静默退出排查与容错机制 |

## `fidelity/` 规则保真

内核与真游戏逐步对拍、路线回放、各轮规则修复与专项审计。

| 文档 | 内容 |
|---|---|
| [`fidelity/lockstep.md`](fidelity/lockstep.md) | Rust 内核 vs 真游戏锁步对拍：第一批结果 |
| [`fidelity/lockstep-coverage.md`](fidelity/lockstep-coverage.md) | 锁步对拍扩大到千场：实体覆盖率与规则差异 |
| [`fidelity/replay-in-game.md`](fidelity/replay-in-game.md) | 把 Rust 路线放回真游戏回放 |
| [`fidelity/bundle-restore-probe.md`](fidelity/bundle-restore-probe.md) | 社区对局包在 v0.114.0 上的忠实恢复探查 |
| [`fidelity/capture-gaps-and-private-fields.md`](fidelity/capture-gaps-and-private-fields.md) | 锁步对拍抓取缺口补齐与私有字段差异核实 |
| [`fidelity/combat-ending-audit.md`](fidelity/combat-ending-audit.md) | 「战斗正在结束」之后的命令与钩子逐处对照 |
| [`fidelity/fork-fixes-round1.md`](fidelity/fork-fixes-round1.md) | 分叉后第 1 轮修复 |
| [`fidelity/fork-fixes-round2.md`](fidelity/fork-fixes-round2.md) | 分叉后第 2 轮修复 |
| [`fidelity/fork-fixes-round3.md`](fidelity/fork-fixes-round3.md) | 分叉后第 3 轮修复 |
| [`fidelity/fork-fixes-round4.md`](fidelity/fork-fixes-round4.md) | 分叉后第 4 轮修复 |
| [`fidelity/fork-fixes-round5.md`](fidelity/fork-fixes-round5.md) | 分叉后第 5 轮修复 |
| [`fidelity/fork-fixes-round6.md`](fidelity/fork-fixes-round6.md) | 分叉后第 6 轮修复 |
| [`fidelity/fork-fixes-round7.md`](fidelity/fork-fixes-round7.md) | 分叉后第 7 轮修复 |
| [`fidelity/fork-fixes-round8.md`](fidelity/fork-fixes-round8.md) | 第 8 轮规则修复 |
| [`fidelity/fork-fixes-round9.md`](fidelity/fork-fixes-round9.md) | 第 9 轮规则修复 |
| [`fidelity/outer-unwind-frame.md`](fidelity/outer-unwind-frame.md) | 回合结束 / 敌方回合途中待选项：`unsupported_outer_unwind_frame` 修复 |
| [`fidelity/hooks-audit.md`](fidelity/hooks-audit.md) | 战斗钩子覆盖对照审计 |
| [`fidelity/lockstep-freerun.md`](fidelity/lockstep-freerun.md) | 锁步对拍连走模式与差异定性 |
| [`fidelity/lockstep-pick-mapping.md`](fidelity/lockstep-pick-mapping.md) | 锁步对拍选牌按身份映射 |
| [`fidelity/numbers-audit.md`](fidelity/numbers-audit.md) | 写死数值对照审计 |
| [`fidelity/relic-coverage.md`](fidelity/relic-coverage.md) | 战斗内遗物触发覆盖与真游戏比对 |
| [`fidelity/snapshot-fidelity.md`](fidelity/snapshot-fidelity.md) | 状态导出 → 再导入保真度 |
| [`fidelity/source-fingerprint.md`](fidelity/source-fingerprint.md) | 原版源码指纹 |
| [`fidelity/transpile-all-cards.md`](fidelity/transpile-all-cards.md) | 全量卡牌转译审计 |
| [`fidelity/transpile-pilot.md`](fidelity/transpile-pilot.md) | 规则转译小样 |
| [`fidelity/versus-rejects.md`](fidelity/versus-rejects.md) | 求解器对比中 Rust 未采纳场的定位与裁决 |
| [`fidelity/lockstep-coverage-uncovered.json`](fidelity/lockstep-coverage-uncovered.json) | 对拍未触发内容清单（生成数据） |
| [`fidelity/relic-catalog.json`](fidelity/relic-catalog.json) | 遗物目录（生成数据） |

## `search/` 搜索

搜索算法的改动、实验、性能剖析与确定性。

| 文档 | 内容 |
|---|---|
| [`search/adaptive-tiers-fix.md`](search/adaptive-tiers-fix.md) | 自适应分级修复 |
| [`search/bound-pruning.md`](search/bound-pruning.md) | 现任解剪枝机制与实测 |
| [`search/divergence-audit.md`](search/divergence-audit.md) | 关键分歧步审计 |
| [`search/dop-determinism.md`](search/dop-determinism.md) | 并行度大于 1 的求解结果确定化 |
| [`search/eval-inventory.md`](search/eval-inventory.md) | 搜索层手写特判清单与消融方案 |
| [`search/eval-single-point.md`](search/eval-single-point.md) | 节点打分与上游现行 C# 的五处结构差异 |
| [`search/inturn-experiments.md`](search/inturn-experiments.md) | 回合内束截断实验（E0~E3） |
| [`search/inturn-truncation-design.md`](search/inturn-truncation-design.md) | 回合内束截断读码分析与设计 |
| [`search/lost-roots.md`](search/lost-roots.md) | 「C# 能赢、Rust 全输」三根丢路审计与修复 |
| [`search/metric-refine-potion.md`](search/metric-refine-potion.md) | 质量口径对齐、逐回合重解与药水边际价值 |
| [`search/node-cap-analysis.md`](search/node-cap-analysis.md) | 节点上限增大反而变差的原因与改法 |
| [`search/parallel-refine.md`](search/parallel-refine.md) | 并行重解与多开局候选 |
| [`search/policy-lab.md`](search/policy-lab.md) | 策略实验台：默认关闭搜索选项实测 |
| [`search/potion-option-value.md`](search/potion-option-value.md) | 药水留存价值小模型 |
| [`search/profile-queen.md`](search/profile-queen.md) | 发布版构建与 CPU 剖析 |
| [`search/profile-real.md`](search/profile-real.md) | 真实场景 CPU 剖析 |
| [`search/search-truncation.md`](search/search-truncation.md) | 与上界无关的截断消融 |
| [`search/slow-node-tail.md`](search/slow-node-tail.md) | 长尾慢战分析（选择分支展开与探针） |
| [`search/speed-ceiling-experiments.md`](search/speed-ceiling-experiments.md) | 单场求解速度天花板实验 |

## `eval/` 评测与语料

语料、参照表、噪声底与原版求解器对比。

| 文档 | 内容 |
|---|---|
| [`eval/reference-table-v3.md`](eval/reference-table-v3.md) | 参照表 V3：三份语料重建、节点上限曲线与主指标基线 |
| [`eval/gatekeeper-yardstick.md`](eval/gatekeeper-yardstick.md) | 守门语料筛选与扩容量尺 |
| [`eval/noise-floor.md`](eval/noise-floor.md) | 调试集噪声底与实验判定规则 |
| [`eval/corpus-community.md`](eval/corpus-community.md) | 社区真实阵容语料转换与批跑 |
| [`eval/csharp-teacher.md`](eval/csharp-teacher.md) | C# 老师路线差距诊断 |
| [`eval/gatekeeper-teacher.md`](eval/gatekeeper-teacher.md) | 守门语料 C# 老师路线对照 |
| [`eval/near-death-set.md`](eval/near-death-set.md) | 濒死局测试集 |
| [`eval/reference-table-v1.md`](eval/reference-table-v1.md) | 参照表 v1 与束宽扫描 |
| [`eval/reference-table-v2.md`](eval/reference-table-v2.md) | 参照表 v2、并行复现与药水定价 |
| [`eval/restored-corpus.md`](eval/restored-corpus.md) | 社区对局包忠实恢复与 C# vs Rust 对比 |
| [`eval/timed-versus.md`](eval/timed-versus.md) | 同时间预算对比工具 |
| [`eval/versus.md`](eval/versus.md) | C# vs Rust 同局面、同时间预算质量对比 |

## 顶层

| 文档 | 内容 |
|---|---|
| [`known-issues.md`](known-issues.md) | 已知问题清单：未修复的、已修复的与接口约定项 |
