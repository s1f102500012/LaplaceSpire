# 文档索引（LaplaceSpire）

本目录记录了 LaplaceSpire 从战斗内核分叉、真游戏锁步验证到整局规划设计的全部工程文档与实验报告。建议按以下主题查阅：

---

## 1. LaplaceSpire 总体架构与推进计划

| 文档 | 内容 |
|---|---|
| [`KERNEL-READINESS-CHECKLIST-2026-12-01.md`](KERNEL-READINESS-CHECKLIST-2026-12-01.md) | **先看这篇**：Step 0 内核就绪清单、回归状态、进程内入口与交接边界 |
| [`LAPLACE-INTERFACE-DECISIONS-2026-12-01.md`](LAPLACE-INTERFACE-DECISIONS-2026-12-01.md) | 内外双核关键接口约定（调用拓扑、回放交接、非线性定价、RNG 流移位） |
| [`LAPLACE-STEP1-PLAN-2026-12-01.md`](LAPLACE-STEP1-PLAN-2026-12-01.md) | Step 1（C# 极薄局外外壳 ⇄ Rust 常驻句柄贯通）验收标准、协议约定与「先 A10 后恐惧模式（Dread）」方向 |
| [`LAPLACE-STEP2-DESIGN-2026-12-01.md`](LAPLACE-STEP2-DESIGN-2026-12-01.md) | Step 2（战斗代理 `CombatOracleNet`、局外模型 `laplace-oracle`、Bellman 动态定价）设计方案 |
| [`LAPLACE-READINESS-AUDIT-2026-12-01.md`](LAPLACE-READINESS-AUDIT-2026-12-01.md) | 升级为 LaplaceSpire 前的五项铺垫现状审计 |
| [`LAPLACE-HOST-SPIKE-2026-12-01.md`](LAPLACE-HOST-SPIKE-2026-12-01.md) | C# 离线整局外壳摸底（局外流程、官方存档快照/分叉、`peek` 试走） |
| [`LAPLACE-RUN-SMOKE-2026-12-01.md`](LAPLACE-RUN-SMOKE-2026-12-01.md) | 全 6 角色 60 局（1,090 场战斗）A10 整局冒烟结果与分析 |

---

## 2. 使用手册与核心接口规范

| 文档 | 内容 |
|---|---|
| [`CLI-REFERENCE.md`](CLI-REFERENCE.md) | `sts2` 命令行全部子命令、批跑、口径 v2 与场景 JSON 完整参考 |
| [`FFI-RESIDENT-HANDLE-2026-12-01.md`](FFI-RESIDENT-HANDLE-2026-12-01.md) | `sts2-ffi` 进程内常驻句柄 C ABI 规范（`create / destroy / solve / trim`） |
| [`RESOURCE-PRICING-2026-12-01.md`](RESOURCE-PRICING-2026-12-01.md) | 外部可注入跨战资源定价结构（`SearchPolicy.pricing`，附 `examples/pricing-*.json`） |
| [`TERMINAL-SUMMARY-2026-12-01.md`](TERMINAL-SUMMARY-2026-12-01.md) | 战斗终局摘要 `CombatTerminalSummary` 结构与校验口径 |
| [`FAST-PRESET-2026-12-01.md`](FAST-PRESET-2026-12-01.md) | 普通战极速档（束宽 24 / 节点 5 千）扫描与选档依据 |
| [`UPSTREAM-HOST-ON-MAC.md`](UPSTREAM-HOST-ON-MAC.md) | 在 macOS 上运行上游离线 C# 宿主的说明 |

---

## 3. 真游戏保真度、规则审计与修复记录

| 文档 | 内容 |
|---|---|
| [`REPLAY-IN-GAME-2026-12-01.md`](REPLAY-IN-GAME-2026-12-01.md) | Rust 求解路线放回真游戏 `sts2.dll` 回放验证（61 根 181 条路线 100% 结局一致） |
| [`LOCKSTEP-2026-11-30.md`](LOCKSTEP-2026-11-30.md) / [`LOCKSTEP-FREERUN-2026-11-30.md`](LOCKSTEP-FREERUN-2026-11-30.md) | 真游戏逐帧锁步对拍与整场连走对拍报告 |
| [`LOCKSTEP-COVERAGE-2026-11-30.md`](LOCKSTEP-COVERAGE-2026-11-30.md) / [`RELIC-COVERAGE-2026-12-01.md`](RELIC-COVERAGE-2026-12-01.md) | 锁步对拍实体与遗物覆盖统计 |
| [`OFFLINE-RUN-FIDELITY-AUDIT-2026-12-01.md`](OFFLINE-RUN-FIDELITY-AUDIT-2026-12-01.md) | 离线跑整局与正式游戏的差异审计（测试模式分支、界面硬约束、RNG 时序） |
| [`COMBAT-ENDING-AUDIT-2026-12-01.md`](COMBAT-ENDING-AUDIT-2026-12-01.md) | 战斗结束瞬间 ~330 处移牌/结算钩子对照审计 |
| [`TRANSPILE-ALL-CARDS-2026-11-30.md`](TRANSPILE-ALL-CARDS-2026-11-30.md) / [`SOURCE-FINGERPRINT-2026-11-30.md`](SOURCE-FINGERPRINT-2026-11-30.md) | 反编译 C# → Rust 自动转译审计与游戏更新源码指纹工具 |
| [`KNOWN-ISSUES.md`](KNOWN-ISSUES.md) | 已确认的内核与搜索已知问题总表 |
| `FORK-FIXES-2026-11-30.md` … `FORK-FIXES-ROUND7-2026-12-01.md` | 分叉后 7 轮规则修复逐条记录 |

---

## 4. 搜索算法、性能剖析与基准评测

| 文档 | 内容 |
|---|---|
| [`SPEED-CEILING-EXPERIMENTS-2026-12-01.md`](SPEED-CEILING-EXPERIMENTS-2026-12-01.md) | 提速天花板实验（一次搜索覆盖多定价、完美排序下限、多选裁剪结论） |
| [`DOP-DETERMINISM-2026-12-01.md`](DOP-DETERMINISM-2026-12-01.md) | 多线程并行确定性修复与验证 |
| [`PARALLEL-REFINE-2026-12-01.md`](PARALLEL-REFINE-2026-12-01.md) | 分轮并行逐回合重解精修 |
| [`PROFILE-REAL-2026-11-30.md`](PROFILE-REAL-2026-11-30.md) | 真实阵容 CPU 性能剖析（模块耗时占比） |
| [`REFERENCE-V3-2026-12-01.md`](REFERENCE-V3-2026-12-01.md) | 三份语料（社区 / 恢复 / 守门）V3 参照表与主指标基线 |
| [`TIMED-VERSUS-2026-12-01.md`](TIMED-VERSUS-2026-12-01.md) / [`VERSUS-REJECTS-2026-12-01.md`](VERSUS-REJECTS-2026-12-01.md) | 与原版 C# 求解器的同时间对比及校验分歧裁决 |
| [`DIVERGENCE-AUDIT-2026-11-30.md`](DIVERGENCE-AUDIT-2026-11-30.md) / [`LOST-ROOTS-2026-11-30.md`](LOST-ROOTS-2026-11-30.md) | 关键分歧步与丢路诊断审计 |
| [`METRIC-REFINE-POTION-2026-11-30.md`](METRIC-REFINE-POTION-2026-11-30.md) / [`POTION-OPTION-VALUE-2026-11-30.md`](POTION-OPTION-VALUE-2026-11-30.md) | v2 折算生命口径与药水边际机会成本分析 |
