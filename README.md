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

项目按 **Step 0 → Step 3** 推进，目前 **Step 0 与 Step 1 已全部完工并合入主线**，主攻方向已切入**恐惧模式（`Dread`）· 进阶 10 · 故障机器人**的「局外 PPO 策略 + 战斗求解器 + 局外搜索」闭环（总路线图见 [`plan/omniscient-planner-roadmap`](docs/plan/omniscient-planner-roadmap.md)）：

- [x] **Step 0：Rust 战斗内核与求解器就绪**（详见 [`plan/kernel-readiness-checklist`](docs/plan/kernel-readiness-checklist.md)）
  - 内核第十、十一轮规则修复已合入主线：第十轮修复双截棍（`NUNCHAKU`）、遗传算法（`GENETIC_ALGORITHM`）降级与 `KNIGHTS_ELITE`；第十一轮修复「牌在结算途中被重新升级后读现升级状态」，覆盖全角色与无色牌共 109 张。
- [x] **Step 1：极薄 C# 局外外壳 ⇄ Rust 常驻句柄贯通**（详见 [`plan/step1-plan`](docs/plan/step1-plan.md) · [`host/protocol`](docs/host/protocol.md) · [`plan/integration-dec02`](docs/plan/integration-dec02.md)）
  - 正式长驻外壳 [`tools/laplace-host/`](tools/laplace-host/) 支持 `Standard / Dread` 模式、进程内 P/Invoke + 真游戏回放、地图边界快照 / 恢复 / 试走（`snapshot / restore / peek`）与动态多进程采样。
- [ ] **Step 2 / 3（进行中）：局外 PPO 策略、换次选重试与策略引导束搜索**
  - **局外 PPO 试点（已合入主线，`python/laplace/rl/`）**：策略头管六类局外界面、战斗全交 Rust 求解器。恐惧模式进阶 10 故障机器人（固定 200 颗 `DRV` 种子 `tau = 0` 评测；每轮 2,000 颗新种子 `tau = 1` 训练）：评测由 `r00` 的 `10/200`（`r28` 为 `96/200`）推进至 `r032` `115/200`、`r036` `117/200`、`r044` `121/200`、`r046` **`127/200`**；训练通关由 `r00` 的 `48/2000`（`r28` 为 `715/2000`）升至目前最高 `r044` **`989/2000`**（`r045` 为 `932/2000`）。合入内核第十、十一轮修复与药水取舍改动后，`r046` 检查点重评达到 **`139/200`**（对原 `r046` 逐种子配对 14 胜 2 负、`p ≈ 0.004`，死在 49 层的局由 30 降至 22；两项改动合并测试、未分开归因）。当前正从 `r046` 退火续训至 `r054`（`lr 3e-5`、`ent_coef 0.006`、`vf_coef 0.5`、`target_kl 0.01`、`lam 0.98`，每 2 轮评测一次，经 `rl/spot.py` 在抢占式机器上从存档续跑；首轮 `r047` 训练 `978/2000`，`KL 0.0054`，熵 `0.458`；详见 [`plan/ppo-pilot`](docs/plan/ppo-pilot.md)）。
  - **策略输入 v2 / v3 / v4 与药水取舍（已合入主线，`feat_ver = 4`）**：在 v2（事件选项内容、选路 11 维下游走法、精英序列旁路，详见 [`plan/policy-inputs-v2`](docs/plan/policy-inputs-v2.md)）基础上合入 v3（前方首领、本幕小怪、13 槽遗物袋队首与 `player` 袋队尾、本幕事件队列、下一幕先古之民 5 组全知旁路及候选牌附魔/苦难嵌入，并补齐商店牌与选牌的升级/附魔/成长字段）与 v4（基于外壳紧邻下一步 `peek` 的选路真实房型/事件/货架/宝箱/遭遇、战斗格战后奖励、事件/休息处结果、选牌结果，以及下一位先古之民选项与牌组结构统计 6 组零初始化支路）。奖励界面「药水栏满时拿新药水、丢哪瓶」改由策略网络决定（原规则热启动、同价值换法算等价，与规则同意率 `0.992`；新参数前 5 轮学习率 `×10`，并加老师 KL `0.1 → 0`）。
  - **训练提速与健壮性修复（已合入主线）**：学习端完成整轮预补齐、多进程编码、可选数据并行（`rl/ppo_fast.py`）并移除策略编码里未使用的 `node_scores`；补齐轮内按块存档断点续跑（`rl/spot.py`）、单场战斗墙钟兜底与单次请求超时，以及偷牌怪草稿记账漏拷、钩子并发与能力主人死亡续行的修复。
  - **换次选重试（已合入主线，`rl/policy_retry.py`）**：基于地图快照分叉的有限偏离搜索；恐惧模式全新 100 颗种子（`DRX-DEFECT-101..200`，≤40 条、偏离 ≤2 步）实测：`r009` 通关 **`59 / 100`**（第 0 趟 6），`r012` 通关 **`63 / 100`**（第 0 趟 16，均 323 场战斗/颗）；最新检查点实测待补（详见 [`plan/policy-retry`](docs/plan/policy-retry.md)）。
  - **整局束搜索 v0 与策略头接入（v0 已合入；`beam-policy-v2` 进行中、未合入）**：手写估值 `v0` 在标准模式 A10 小样实测束宽 4 通关 `9/18`、束宽 6 通关 `8/14`（无同种子对照，恐惧模式未跑；见 [`plan/macro-beam-v0-results`](docs/plan/macro-beam-v0-results.md)）。分支 `python/beam-policy-v2` 已实现全界面策略头接管、概率门控、保送主线、价值混合排序与按幕预算，完成单测与单种子冒烟（未合入主线，详见 [`plan/omniscient-planner-roadmap`](docs/plan/omniscient-planner-roadmap.md)）。

### 关键实测数据速览（离线宿主 · `v0.114.0`，未实机验证）

| 检验维度 | 实测结果 | 口径与说明 |
|---|---|---|
| **单元与集成测试** | Rust **467/467** + Python 回归通过 | 主线回归 |
| **真游戏锁步对拍** | **458 场 / 11,588 步，0 发散** | 随机生成语料（覆盖 `Standard / Dread`） |
| **求解路线真游戏回放** | **61 / 61** 结局完全一致，**高估 0 根** | 终局摘要七项各 61/61 一致 |
| **对比原版 C# 求解器** | 胜场 **72 vs 68**，折算战损 **35.3 vs 36.7** | A10 精英/首领 114 场有效，4 线程 |
| **恐惧模式局外 PPO（单趟）** | 评测 **`r046 127/200`**（重评 **`139/200`**）；训练最高 **`r044 989/2000`** | 离线实测（故障机器人 `Dread` A10，评测 `DRV` 固定 200 颗 `tau=0`：`r00 10` / `r28 96` / `r32 115` / `r36 117` / `r44 121` / `r46 127`；训练 `tau=1` 2,000 新种子/轮：`r45 932`，退火首轮 `r047 978`；`139/200` 为合入内核十/十一轮与药水取舍后对 `r046` 重评，配对原 `r046` 14 胜 2 负 `p≈0.004`，两项未分开测） |
| **恐惧模式换次选重试** | `r009` **`59 / 100`**；`r012` **`63 / 100`** | 实测（`DRX-DEFECT-101..200`，≤40 条、偏离 ≤2 步；第 0 趟分别为 6 与 16；最新检查点待补） |
| **恐惧模式第三幕首领探针** | 2× / 4× 求解预算各翻盘 1 场，最终通关 **0 / 35** | 实测（`r012` 35 场三幕首领败局分叉重解；确认主因为牌组/血量余量） |
| **整局束搜索 v0（标准 A10）** | 束宽 4 **`9 / 18`**；束宽 6 **`8 / 14`** | 实测（手写估值，无同种子对照；恐惧模式未跑） |
| **束搜索接策略头（未合入）** | 单种子冒烟贯通（B=1 逐步一致；B=4 到 49 层、110 场真解） | 实测（分支 `python/beam-policy-v2`，仅 1 颗种子流程冒烟，批量对比待补） |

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
| **总路线图（最新）** | [`plan/omniscient-planner-roadmap`](docs/plan/omniscient-planner-roadmap.md)（含三级漏斗、三臂对比与后续排序） |
| **PPO 试点与策略输入 v2** | [`plan/ppo-pilot`](docs/plan/ppo-pilot.md) · [`plan/policy-inputs-v2`](docs/plan/policy-inputs-v2.md) · [`plan/policy-head-v1`](docs/plan/policy-head-v1.md) |
| **换次选重试与整局束搜索** | [`plan/policy-retry`](docs/plan/policy-retry.md) · [`plan/macro-beam-v0-results`](docs/plan/macro-beam-v0-results.md) · [`host/protocol`](docs/host/protocol.md) |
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
