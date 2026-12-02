# LaplaceSpire（拉普拉斯之塔）

**简体中文** | [English](README_EN.md)

[![License: MIT](https://img.shields.io/badge/License-MIT-blue.svg)](LICENSE)
[![Game Version](https://img.shields.io/badge/Slay%20the%20Spire%202-v0.114.0-orange.svg)](#当前进度)
[![Target Mode](https://img.shields.io/badge/Mode-A10%20%E2%86%92%20Dread-purple.svg)](#当前进度)
[![Core](https://img.shields.io/badge/Core-Rust%20%7C%20C%23-informational.svg)](#系统架构)

> **面向《杀戮尖塔 2》的全知双核极限规划系统——先以标准模式进阶 10（A10）打通全链路，随后主攻难度更高的恐惧模式（`Dread`）。**

---

## 这是什么？

物理学家拉普拉斯设想过一个“拉普拉斯妖”：若知晓系统此刻的全部状态，便能推演一切未来。《杀戮尖塔 2》看似充满随机性，但在底层是完全确定性的伪随机系统——一串种子从第 1 层开局那一刻起，就锁死了全部抽牌顺序、房间队列、遗物袋顺序与各条随机数流。

**LaplaceSpire** 将这一特性推向极限，采用**局内精确求解 + 局外神经规划**的双核分工：

- **局内（占整局 ~86% 步数）**：不靠神经网络蒙牌，直接由独立 Rust 战斗内核与束搜索求解器（`laplace-kernel`）在完美信息下算尽每一场战斗；
- **局外（占整局 ~14% 步数）**：用极薄一层 C# 无头外壳托管官方 `sts2.dll` 处理地图、选牌、商店、事件、休息与战后结算，再由专职局外神经网络（`laplace-oracle`）与整局全知束搜索（`laplace-planner`）把三幕百余步构筑决策当成一盘明牌棋来下；
- **内外数学统一**：每次进战前，由局外价值网络实时差分计算出当前局面的非线性生命价值表、逐槽药水价格、最大生命与金币单价（**Bellman 动态定价**），直接注入 Rust 求解器作为本场目标函数。

---

## 系统架构

```mermaid
flowchart TD
    P["laplace-planner（整局全知束搜索 · Step 3）
    按层保留最优整局分支 · 全局路线与构筑规划"]
    O["laplace-oracle（局外专职模型 · Step 2）
    全卡组 Set Transformer · CombatOracleNet 代理 · Bellman 动态定价"]
    H["laplace-host（极薄 C# 局外外壳 · Step 1）
    托管官方 sts2.dll 跑局外与真游戏回放 · 房间边界快照 / 恢复 / 试走"]
    K["laplace-kernel（Rust 战斗内核与求解器 · Step 0）
    独立 v0.114.0 全六角色战斗规则与束搜索 · 可注入定价 · 多线程确定性"]

    P -->|"先验剪枝 / 估值 / 动态定价"| O
    O -->|"逐行 JSON（仅 14% 局外步）"| H
    H -->|"进程内 P/Invoke（常驻句柄 C ABI）"| K
```

---

## 当前进度

项目按 **Step 0 → Step 3** 推进，路线已调整为**「搜索先行、模型接力、随后进入 RL 闭环」**（详见 [`plan/route-search-first`](docs/plan/route-search-first.md) · [`plan/route-followup-6`](docs/plan/route-followup-6.md)）。目前 **Step 0 与 Step 1 已全部完工并合入主线**，正处于 **Step 2 / Step 3 交叉攻坚阶段**（先聚焦标准模式 A10 故障机器人单角色拉高通关率与模型闭环，随后扩展至全六角色与恐惧模式 `Dread`）：

- [x] **Step 0：Rust 战斗内核与求解器就绪**（详见 [`plan/kernel-readiness-checklist`](docs/plan/kernel-readiness-checklist.md)）
- [x] **Step 1：极薄 C# 局外外壳 ⇄ Rust 常驻句柄贯通**（详见 [`plan/step1-plan`](docs/plan/step1-plan.md) · [`host/protocol`](docs/host/protocol.md) · [`plan/integration-dec02`](docs/plan/integration-dec02.md)）
  - 正式长驻外壳 [`tools/laplace-host/`](tools/laplace-host/) 支持 `Standard / Dread` 模式、进程内 P/Invoke + 真游戏回放、房间边界快照/恢复/试走（`snapshot / restore / peek`）、第 48 层非最终双首领自动判定与常驻内存上限保护。
  - 全事件逐项走查、离线整局保真度审计、恐惧模式审计与云端 Linux 64 核分片批跑流水线已打通。
- [ ] **Step 2 / 3（进行中）：整局束搜索、局外估值模型与 RL 闭环**
  - **启发式基线（M0）**：完成四套启发式局外策略及带扰动版本（`<policy>@<eps>`），2,471 颗全新 A10 种子批跑验证 `GreedyElite` 全角色总胜率 **22.1%**（显著高于 `Balanced` 13.8%）。
  - **整局束搜索（`macro-beam v0`）**：已实现按层束搜索、小生境配额、续跑对比与 9 组局外策略/选牌分叉开关（详见 [`plan/macro-beam-v0-results`](docs/plan/macro-beam-v0-results.md)）；离线宿主 A10 故障机器人 259 颗全新种子 `v0` 基线为 **37.5%**（第 48 层双首领定价修正同种子配对净增 **+3.7 pp**）。
  - **局外估值模型（`laplace-oracle`）**：分支 `python/laplace-oracle-v1` 已迭代至 **v1.2**（来源条件、残差基线、战斗遥测、辅助掉血头与按折标准化评测）；在现有数据上全角色束搜索第 12~33 层折外 AUROC 已由手写 `V_0` 的 **0.579** 提升至 **0.756**（详见 [`plan/laplace-oracle-v1-spec`](docs/plan/laplace-oracle-v1-spec.md)）。
  - **当前推进**：云端新机正执行故障机器人 A10 9 组同种子束搜索对照 + 18,000 局扰动贪心采集 + 最优组束搜索；后续将按验收门禁接入神经估值/经验先验（Expert Iteration），再补齐候选动作策略头进入同种子策略 RL（GRPO），冲刺单角色高胜率并推广至全六角色与 `Dread` 模式。

### 关键实测数据速览（离线宿主 · `v0.114.0`）

| 检验维度 | 实测结果 | 说明 |
|---|---|---|
| **单元与集成测试** | Rust **467/467** + Python **157+** 全部通过 | 主线回归全绿 |
| **真游戏锁步对拍** | **458 场 / 11,588 步，0 发散** | 随机生成语料（覆盖 `Standard / Dread`） |
| **求解路线真游戏回放** | **61 / 61** 结局完全一致，**高估 0 根** | 终局摘要七项各 61/61 一致 |
| **对比原版 C# 求解器** | 胜场 **72 vs 68**，折算战损 **35.3 vs 36.7** | A10 精英/首领 114 场有效，4 线程 |
| **贪心全量基线（A10）** | `GreedyElite` **22.1%** vs `Balanced` **13.8%** | 2,471 颗全新种子、全六角色（故障机器人 13.7% vs 7.7%） |
| **整局束搜索基线（A10）** | 故障机器人 `v0` **37.5%（97/259）** | 全新云端种子；第 48 层双首领修正配对净增 **+3.7 pp**（108 种子） |
| **局外估值模型 v1.2** | 束搜索 `f12-33` AUROC **0.756**（`V_0` 0.579） | 5 折按种子折外（`python/laplace-oracle-v1`，含战斗遥测） |

---

## 快速开始（独立战斗内核 CLI）

独立 Rust 战斗内核与求解器**不依赖游戏本体和 C#**，安装 Rust 工具链即可编译运行：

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

> [!NOTE]
> - 完整的 CLI 子命令（`new` / `solve` / `solve-host` / `step` / `bench` / `evaluate` / `compare` / `diff-state` / `audit-divergence` / `trace-ref`）、策略与定价 JSON 写法以及场景格式规范，请参阅 [**`docs/reference/cli.md`**](docs/reference/cli.md)。
> - 若需运行与真游戏 `sts2.dll` 联动的锁步对拍器或离线外壳，需自备本地正版《杀戮尖塔 2》v0.114.0 与 .NET SDK（本仓库不包含任何游戏本体文件），配置方法见 [`tools/lockstep-host/README.md`](tools/lockstep-host/README.md)。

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
| `python/` | `laplace` Python 套件：外壳客户端、启发式局外策略、整局束搜索、云端分片采集、战斗/局外模型训练与评测 |
| `scenarios/` | 快速上手示例场景与基准测试场景 |
| `corpus/` | 社区真实阵容（`community/`）、恢复原局（`restored/`）与守门语料及参照表 |
| `tools/` | 正式 C# 局外外壳（`laplace-host/`）、真游戏锁步对拍（`lockstep-host/`）、云端批跑脚本（`cloud/`）、源码指纹与策略实验脚本 |
| `docs/` | 架构计划、接口规范、保真度审计、性能剖析与已知问题（索引见 [`docs/README.md`](docs/README.md)） |

---

## 核心文档导航

| 类别 | 推荐入口 |
|---|---|
| **架构与最新路线** | [`plan/route-search-first`](docs/plan/route-search-first.md) → [`plan/route-followup-6`](docs/plan/route-followup-6.md) · [`plan/laplace-oracle-v1-spec`](docs/plan/laplace-oracle-v1-spec.md) |
| **整局束搜索与外壳** | [`plan/macro-beam-v0-results`](docs/plan/macro-beam-v0-results.md) · [`host/protocol`](docs/host/protocol.md) · [`plan/integration-dec02`](docs/plan/integration-dec02.md) |
| **CLI 与场景规范** | [`docs/reference/cli.md`](docs/reference/cli.md) |
| **接口与资源定价** | [`reference/ffi-resident-handle`](docs/reference/ffi-resident-handle.md) · [`reference/resource-pricing`](docs/reference/resource-pricing.md) |
| **保真验证与已知问题** | [`fidelity/replay-in-game`](docs/fidelity/replay-in-game.md) · [`known-issues`](docs/known-issues.md) |
| **全部文档索引** | [`docs/README.md`](docs/README.md) |

---

## 来源、致谢与许可

本项目以 **MIT License** 开源，许可全文见 [`LICENSE`](LICENSE)，上游来源与第三方权利声明见 [`NOTICE.md`](NOTICE.md) 和 [`THIRD_PARTY_NOTICES.md`](THIRD_PARTY_NOTICES.md)。

- 战斗模拟内核与搜索最初分叉自开源项目 **[CombatSolver](https://github.com/Torch1230/CombatSolver)**（MIT，提交 `b3398d8e`，其部分战斗模拟实现衍生自 **[Random Foreseer](https://github.com/hotwords123/StS2.RandomForeseer)**，MIT）。
- 离线无头托管的部分技巧与原型片段参考/改编自 **[AlphaDefect](https://github.com/hmty-CHEN/AlphaDefect-Public)**（MIT）。
- *Slay the Spire 2* 是 Mega Crit 的作品。本仓库不包含任何游戏本体资源或程序集，与 Mega Crit 无隶属关系。
