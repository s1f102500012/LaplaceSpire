# LaplaceSpire（拉普拉斯之塔）

**简体中文** | [English](README_EN.md)

[![License: MIT](https://img.shields.io/badge/License-MIT-blue.svg)](LICENSE)
[![Game Version](https://img.shields.io/badge/Slay%20the%20Spire%202-v0.114.0-orange.svg)](#当前进度)
[![Target Mode](https://img.shields.io/badge/Mode-Dread%20A10-purple.svg)](#当前进度)
[![Core](https://img.shields.io/badge/Core-Rust%20%7C%20C%23%20%7C%20Python-informational.svg)](#系统架构)

> **面向《杀戮尖塔 2》（`v0.114.0`）的全知双核求解与规划系统**：独立 Rust 内核在战斗内精确求解，局外由 C# 无头外壳驱动官方 `sts2.dll`，配合全知 PPO 策略网络与有限偏离搜索主攻恐惧模式（`Dread`）进阶 10。

---

## 这是什么？

物理学家拉普拉斯设想过一个“拉普拉斯妖”：若知晓系统此刻的全部状态，便能推演一切未来。《杀戮尖塔 2》看似充满随机性，但在底层是完全确定性的伪随机系统——一串种子从第 1 层开局那一刻起，就锁死了全部抽牌顺序、房间队列、遗物袋顺序与各条随机数流。

**LaplaceSpire** 将这一特性推向极限，不把战斗和构筑塞进同一个端到端模型，而是拆成两层专职求解：

- **局内（独立 Rust 战斗内核与束搜索）**：`laplace-kernel` 完整复刻 `v0.114.0` 六角色战斗规则，在完美信息下求解每场战斗的最优出牌序列，支持可注入的资源定价（`ResourcePricing`）。
- **局外（C# 无头外壳 + 全知策略网络与外层搜索）**：`laplace-host` 托管官方 `sts2.dll` 处理地图、选牌、商店、事件、休息、药水取舍与战后结算，支持房间边界快照分叉与紧邻下一步预看（`snapshot / restore / peek`）；Python 侧的局外 PPO 策略网络（`feat_ver = 4`）负责单趟决策，外层由有限偏离重试（`policy_retry`）与策略引导束搜索负责求解硬种子。

---

## 系统架构

```mermaid
flowchart TD
    P["外层搜索（Step 3 · python/laplace/rl & search）
    换次选重试（有限偏离早停）· 策略引导束搜索"]
    O["局外策略网络（Step 2 · feat_ver = 4）
    Set Transformer · 全知队列与下一步预看 · PPO 强化学习"]
    H["laplace-host（Step 1 · 极薄 C# 无头外壳）
    托管官方 sts2.dll 跑局外与真游戏回放 · 快照分叉与预看"]
    K["laplace-kernel（Step 0 · Rust 战斗内核与求解器）
    独立 v0.114.0 六角色规则与束搜索 · 可注入定价 · 确定性"]

    P -->|"候选排序 / 快照分叉"| O
    O -->|"局外动作（逐行 JSON）"| H
    H -->|"进程内 P/Invoke（常驻句柄 C ABI）"| K
```

---

## 当前进度

- [x] **Step 0：Rust 战斗内核与求解器**（[`plan/kernel-readiness-checklist`](docs/plan/kernel-readiness-checklist.md)）
  - 完成 `v0.114.0` 独立战斗引擎、束搜索求解器、常驻句柄 C ABI 与截至第十一轮的规则修复（含双截棍 `NUNCHAKU`、遗传算法 `GENETIC_ALGORITHM` 降级、`KNIGHTS_ELITE` 及全角色与无色牌共 109 张结算途中重升级现读）。
- [x] **Step 1：C# 无头外壳 ⇄ Rust 进程内贯通**（[`host/protocol`](docs/host/protocol.md)）
  - [`tools/laplace-host/`](tools/laplace-host/) 支持 `Standard / Dread` 模式、进程内求解与真游戏回放、地图边界快照与紧邻下一步预看（`snapshot / restore / peek`）。
- [x] **Step 2：恐惧模式局外 PPO 与全知输入（故障机器人）**（[`plan/ppo-pilot`](docs/plan/ppo-pilot.md)）
  - 策略网络接管六类局外界面及奖励界面药水取舍（规则热启动，等价类同意率 `0.992`），输入演进至 `feat_ver = 4`（全局全知队列 + 紧邻下一步 `peek` 准确结果 + 牌组结构统计），并配齐学习端多进程加速（`rl/ppo_fast.py`）与抢占式断点续跑（`rl/spot.py`）。当前正进行 `r046 → r054` 退火微调。
- [ ] **Step 3（进行中）：整局求解、实机验证与多角色扩展**（[`plan/omniscient-planner-roadmap`](docs/plan/omniscient-planner-roadmap.md)）
  - 换次选重试（[`rl/policy_retry.py`](python/laplace/rl/policy_retry.py)）与策略引导束搜索（`search/policy_actor.py`，`--policy-actor`）已合入主线；实机照打模组（分支 `tools/replay-mod`）在旁支验证中；下一步推进多局实机照打验证、第 48 层双首领规则定价与其余角色扩展。

---

## 关键实测数据（离线宿主 · `v0.114.0`，未批量实机验证）

| 维度 | 实测结果 | 样本与口径 |
|---|---|---|
| **单元与集成测试** | Rust **467/467** + Python 回归通过 | 主线回归 |
| **战斗内核保真** | 锁步对拍 **458 场 / 11,588 步，0 发散**；真游戏回放 **61 / 61** 一致 | 随机生成语料（`Standard / Dread`）；回放 0 高估 |
| **对比原版 C# 求解器** | 胜场 **72 vs 68**，折算战损 **35.3 vs 36.7** | A10 精英 / 首领 114 场有效，4 线程 |
| **恐惧模式单趟纯策略** | **`127 / 200`（63.5%）** → 重评 **`139 / 200`（69.5%）** | 故障机器人 `Dread` A10，固定 200 颗 `DRV` 种子 `tau = 0`（起点 `r00` 为 `10 / 200`；`139 / 200` 为合入内核十/十一轮修复与药水取舍后对 `r046` 重评，配对原 `r046` 14 胜 2 负 `p ≈ 0.004`，两项未分开测） |
| **恐惧模式换次选重试** | **`95 / 100`（95.0%）** | 故障机器人 `Dread` A10，`r033` 检查点，100 颗全新 `DRX` 种子，每颗 ≤40 条路线、偏离 ≤2 步（第 0 趟 `53 / 100`，共 528 条路线，均 5.3 条/颗） |
| **带界面实机照打** | **1 / 1** 通关（1,017 个核对点全一致） | 分支 `tools/replay-mod`（未合入），单局验证；多局分层实机验证待跑 |

> 完整逐轮训练曲线（`r00 → r46` 及退火）、消融实验、旧基线（`r009 / r012` 重试、标准模式 `macro-beam v0`）与口径说明见 [`docs/plan/ppo-pilot.md`](docs/plan/ppo-pilot.md) 与 [`docs/plan/policy-retry.md`](docs/plan/policy-retry.md)。

---

## 快速开始（独立战斗内核 CLI）

独立 Rust 战斗内核与求解器**不依赖游戏本体和 .NET**，安装 Rust 工具链即可编译运行：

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
> - 完整 CLI 子命令、定价 JSON 与场景格式见 [`docs/reference/cli.md`](docs/reference/cli.md)。
> - 运行与 `sts2.dll` 联动的锁步对拍器或无头外壳需自备本地正版《杀戮尖塔 2》`v0.114.0` 与 .NET SDK（本仓库不含任何游戏本体文件），配置见 [`tools/lockstep-host/README.md`](tools/lockstep-host/README.md)。

---

## 仓库导览

| 目录 | 说明 |
|---|---|
| `sts2-types` | 实体 ID 枚举、标志位、确定性 RNG 与十进制数值类型 |
| `sts2-kernel` | 战斗状态、规则结算引擎、快照导入导出（`LiveStateJson`）与终局摘要 |
| `sts2-content` | `v0.114.0` 全六角色与无色卡牌、能力、遗物、药水、怪物与卡池规则 |
| `sts2-search` | 战斗束搜索、并行重解精修、置换表、偏序约简与可注入资源定价 |
| `sts2-ffi` | C ABI 动态库（`sts2_combat_rs`），提供进程内常驻句柄入口 |
| `sts2-cli` | 独立命令行工具 `sts2`（建局、求解、批跑、回放与诊断） |
| `python/` | `laplace` 套件：外壳客户端、全知特征与策略模型、PPO 训练、重试与束搜索 |
| `tools/` | C# 无头外壳（`laplace-host/`）、真游戏锁步对拍（`lockstep-host/`）与批跑脚本 |
| `scenarios/` · `corpus/` | 示例场景、社区真实阵容与守门语料 |
| `docs/` | 路线图、实验记录、接口规范、保真审计与已知问题（索引见 [`docs/README.md`](docs/README.md)） |

---

## 核心文档

| 类别 | 文档 |
|---|---|
| **当前路线图** | [`plan/omniscient-planner-roadmap`](docs/plan/omniscient-planner-roadmap.md) |
| **局外 PPO 与策略输入** | [`plan/ppo-pilot`](docs/plan/ppo-pilot.md) · [`plan/policy-inputs-v2`](docs/plan/policy-inputs-v2.md) · [`plan/policy-head-v1`](docs/plan/policy-head-v1.md) |
| **外层搜索与外壳协议** | [`plan/policy-retry`](docs/plan/policy-retry.md) · [`host/protocol`](docs/host/protocol.md) |
| **CLI 与接口参考** | [`reference/cli`](docs/reference/cli.md) · [`reference/ffi-resident-handle`](docs/reference/ffi-resident-handle.md) · [`reference/resource-pricing`](docs/reference/resource-pricing.md) |
| **保真验证与已知问题** | [`fidelity/replay-in-game`](docs/fidelity/replay-in-game.md) · [`known-issues`](docs/known-issues.md) · [`docs/README.md`](docs/README.md) |

---

## 来源、致谢与许可

本项目以 **MIT License** 开源，详见 [`LICENSE`](LICENSE)、[`NOTICE.md`](NOTICE.md) 与 [`THIRD_PARTY_NOTICES.md`](THIRD_PARTY_NOTICES.md)。

- 战斗模拟内核与搜索最初分叉自 **[CombatSolver](https://github.com/Torch1230/CombatSolver)**（MIT，提交 `b3398d8e`，其部分战斗模拟衍生自 **[Random Foreseer](https://github.com/hotwords123/StS2.RandomForeseer)**，MIT）。
- 离线无头托管的部分技巧与原型片段参考/改编自 **[AlphaDefect](https://github.com/hmty-CHEN/AlphaDefect-Public)**（MIT）。
- *Slay the Spire 2* 是 Mega Crit 的作品。本仓库不包含任何游戏本体资源或程序集，与 Mega Crit 无隶属关系。
