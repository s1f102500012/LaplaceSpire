# LaplaceSpire（拉普拉斯之塔）

[![License: MIT](https://img.shields.io/badge/License-MIT-blue.svg)](LICENSE)
[![Game Version](https://img.shields.io/badge/Slay%20the%20Spire%202-v0.114.0-orange.svg)](#当前进度)
[![Language](https://img.shields.io/badge/Core-Rust%20%7C%20C%23-informational.svg)](#系统架构)

> **面向《杀戮尖塔 2》（Ascension 10）的全知双核极限规划系统。**  
> An omniscient dual-core planning & solver system for **Slay the Spire 2** (v0.114.0, Ascension 10), pairing a high-fidelity Rust combat solver with a dedicated out-of-combat neural planner to explore the theoretical win-rate ceiling of each seed.

---

## 这是什么？

物理学家拉普拉斯设想过一个“拉普拉斯妖”：若知晓系统此刻的全部状态，便能推演一切未来。《杀戮尖塔 2》看似充满随机性，但在底层是完全确定性的伪随机系统——一串种子从第 1 层开局那一刻起，就锁死了全部抽牌顺序、房间队列、遗物袋顺序与各条随机数流。

**LaplaceSpire** 将这一特性推向极限，采用**局内精确求解 + 局外神经规划**的双核分工：

- **局内（占整局 ~86% 步数）**：不靠神经网络蒙牌，直接由独立 Rust 战斗内核与束搜索求解器（`laplace-kernel`）在完美信息下算尽每一场战斗；
- **局外（占整局 ~14% 步数）**：用极薄一层 C# 无头外壳托管官方 `sts2.dll` 处理地图、选牌、商店、事件、休息与战后结算，再由专职局外神经网络（`laplace-oracle`）与整局全知束搜索（`laplace-planner`）把三幕百余步构筑决策当成一盘明牌棋来下；
- **内外数学统一**：每次进战前，由局外价值网络实时差分计算出当前局面的非线性生命价值表、逐槽药水价格、最大生命与金币单价（**Bellman 动态定价**），直接注入 Rust 求解器作为本场目标函数。

---

## 系统架构

```text
               ┌───────────────────────────────────────────┐
               │  laplace-planner（整局全知束搜索，Step 3）  │
               │   按层保留最优整局分支 · 规划路线与构筑      │
               └─────────────────────┬─────────────────────┘
                                     │ 先验剪枝 / 估值 / 动态定价
               ┌─────────────────────▼─────────────────────┐
               │   laplace-oracle（局外专职模型，Step 2）    │
               │ • 全卡组 Set Transformer（全知特征输入）     │
               │ • CombatOracleNet（静态战斗代理，毫秒快筛）  │
               │ • Bellman 动态定价（实时下发血/药/金汇率）   │
               └─────────────────────┬─────────────────────┘
                                     │ 逐行 JSON（仅 14% 局外步）
               ┌─────────────────────▼─────────────────────┐
               │   laplace-host（极薄 C# 局外外壳，Step 1）  │
               │ • 托管官方 sts2.dll 跑局外与真游戏回放       │
               │ • 房间边界无损快照 / 恢复 / 试走读未来       │
               └─────────────────────┬─────────────────────┘
                                     │ 进程内 P/Invoke（常驻句柄 C ABI）
               ┌─────────────────────▼─────────────────────┐
               │  laplace-kernel（Rust 战斗内核与求解器）    │
               │ • 独立 v0.114.0 全六角色战斗规则与束搜索     │
               │ • 支持可注入的资源定价与多线程确定性求解      │
               └───────────────────────────────────────────┘
```

---

## 当前进度

项目正按 **Step 0 → Step 3** 渐进推进，目前处于 **Step 1（双核贯通）开发中**。先以标准模式进阶 10 把整条链路跑通，之后主攻更难的恐惧模式（`Dread`）：

- [x] **Step 0：Rust 战斗内核与求解器就绪**（主线已收敛，详见 [`docs/KERNEL-READINESS-CHECKLIST-2026-12-01.md`](docs/KERNEL-READINESS-CHECKLIST-2026-12-01.md)）
  - **规则保真**：467 项单元/集成测试全绿；随机生成锁步对拍 **458 场 / 11,588 步 0 发散**；真实恢复根 **61 / 61 路线放回真游戏 `sts2.dll` 结局完全一致（高估 0 根）**，终局摘要七项各 61/61 一致。
  - **求解实力**：A10 精英/首领 120 场同机 4 线程对比原版 C# 求解器，胜场 **72 vs 68**、平均折算战损 **35.3 vs 36.7**（114 场双方均有有效结果；Rust 默认含逐回合重解，耗时中位数约为原版的 3 倍）；不限时下任意并行度结果逐字确定。
  - **进程内常驻接口**：`sts2-ffi` 常驻句柄 C ABI（`create / destroy / solve / trim`），连解 400 场常驻内存稳定约 90 MB、零 panic 越界；普通战极速档（束宽 24 / 5k 节点）相对生产档胜负翻转仅 0.71%、平均多掉血 1.07 点。
- [ ] **Step 1：极薄 C# 局外外壳 ⇄ Rust 常驻句柄贯通（进行中）**
  - 离线摸底与 6 角色 60 局（1,090 场战斗）整局冒烟已跑通（详情见 [`docs/LAPLACE-STEP1-PLAN-2026-12-01.md`](docs/LAPLACE-STEP1-PLAN-2026-12-01.md) 与 [`docs/LAPLACE-RUN-SMOKE-2026-12-01.md`](docs/LAPLACE-RUN-SMOKE-2026-12-01.md)）。
  - 正在完成正式长驻外壳、进程内 P/Invoke 闭环、测试模式修正与正式游戏只读对照。
- [ ] **Step 2：训练战斗代理 `CombatOracleNet`、局外专职模型 `laplace-oracle` 与 Bellman 动态定价**（设计方案已出、待 Step 1 完成后按里程碑检验，见 [`docs/LAPLACE-STEP2-DESIGN-2026-12-01.md`](docs/LAPLACE-STEP2-DESIGN-2026-12-01.md)）
- [ ] **Step 3：整局全知束搜索 `laplace-planner` 与全六角色 A10 冲榜**

---

## 快速开始（独立战斗内核 CLI）

独立 Rust 战斗内核与求解器**不依赖游戏本体和 C#**，装好 Rust 工具链即可直接编译运行：

```bash
# 1. 构建 release 版命令行工具
cargo build --release -p sts2-cli

# 2. 查看内核版本与支持实体数量
target/release/sts2 info

# 3. 求解一个示例战斗场景
target/release/sts2 solve scenarios/silent-two-enemies.json --nodes 20000

# 4. 用生产配置批量评测社区真实阵容语料
target/release/sts2 bench corpus/community/scenarios \
    --policy tools/policy-lab/policies/prod.json \
    --boss-policy tools/policy-lab/policies/prod-boss.json \
    --refine-turns 3 --jobs 2 -o target/bench-community.json
```

> 完整的 CLI 子命令（`new` / `solve` / `solve-host` / `step` / `bench` / `evaluate` / `compare` / `diff-state` / `audit-divergence` / `trace-ref`）、策略与定价 JSON 写法以及场景格式规范，见 [**`docs/CLI-REFERENCE.md`**](docs/CLI-REFERENCE.md)。  
> 若需运行与真游戏 `sts2.dll` 联动的锁步对拍器或离线外壳，需要自备本地正版《杀戮尖塔 2》v0.114.0 与 .NET SDK（本仓库不包含任何游戏本体文件），配置见 [`tools/lockstep-host/README.md`](tools/lockstep-host/README.md)。

---

## 仓库导览

| 目录 / 文件 | 说明 |
|---|---|
| `sts2-types` | 实体 ID 枚举、标志位、确定性 RNG 与十进制数值类型 |
| `sts2-kernel` | 战斗状态、规则结算引擎、快照导入导出（`LiveStateJson`）与终局摘要 |
| `sts2-content` | 全部角色卡牌、能力、遗物、药水、怪物与卡池规则实现（v0.114.0） |
| `sts2-search` | 战斗束搜索、并行重解精修、置换表、偏序约简与可注入资源定价 |
| `sts2-ffi` | C ABI 动态库（`sts2_combat_rs`），含游戏宿主入口与进程内常驻句柄 |
| `sts2-cli` | 独立命令行工具 `sts2`（建局、求解、批跑、回放、对比与诊断） |
| `scenarios/` | 快速上手示例场景与基准测试场景 |
| `corpus/` | 社区真实阵容（`community/`）、恢复原局（`restored/`）与守门语料及参照表 |
| `tools/` | 真游戏锁步对拍（`lockstep-host/`）、外壳摸底（`laplace-host-spike/`）、源码指纹（`source-fingerprint/`）、转译审计（`transpile-pilot/`）与策略实验脚本 |
| `docs/` | 架构计划、接口规范、保真度审计、性能剖析与已知问题（索引见 [`docs/README.md`](docs/README.md)） |

---

## 核心文档导航

- **架构与推进计划**：[`docs/KERNEL-READINESS-CHECKLIST-2026-12-01.md`](docs/KERNEL-READINESS-CHECKLIST-2026-12-01.md) → [`docs/LAPLACE-STEP1-PLAN-2026-12-01.md`](docs/LAPLACE-STEP1-PLAN-2026-12-01.md) → [`docs/LAPLACE-STEP2-DESIGN-2026-12-01.md`](docs/LAPLACE-STEP2-DESIGN-2026-12-01.md)
- **CLI 与场景格式完整手册**：[`docs/CLI-REFERENCE.md`](docs/CLI-REFERENCE.md)
- **常驻 C ABI 与外部资源定价规范**：[`docs/FFI-RESIDENT-HANDLE-2026-12-01.md`](docs/FFI-RESIDENT-HANDLE-2026-12-01.md) · [`docs/RESOURCE-PRICING-2026-12-01.md`](docs/RESOURCE-PRICING-2026-12-01.md)
- **真游戏回放验证与已知问题**：[`docs/REPLAY-IN-GAME-2026-12-01.md`](docs/REPLAY-IN-GAME-2026-12-01.md) · [`docs/KNOWN-ISSUES.md`](docs/KNOWN-ISSUES.md)
- **全部文档索引**：[`docs/README.md`](docs/README.md)

---

## 来源、致谢与许可

本项目以 **MIT License** 开源，许可全文见 [`LICENSE`](LICENSE)，上游来源与第三方权利声明见 [`NOTICE.md`](NOTICE.md) 和 [`THIRD_PARTY_NOTICES.md`](THIRD_PARTY_NOTICES.md)。

- 战斗模拟内核与搜索最初分叉自开源项目 **[CombatSolver](https://github.com/Torch1230/CombatSolver)**（MIT，提交 `b3398d8e`，其部分战斗模拟实现衍生自 **[Random Foreseer](https://github.com/hotwords123/StS2.RandomForeseer)**，MIT）。
- 离线无头托管的部分技巧与原型片段参考/改编自 **[AlphaDefect](https://github.com/hmty-CHEN/AlphaDefect-Public)**（MIT）。
- *Slay the Spire 2* 是 Mega Crit 的作品。本仓库不包含任何游戏本体资源或程序集，与 Mega Crit 无隶属关系。
