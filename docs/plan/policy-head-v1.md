# 局外动作策略头 v1（阶段 A：离线热启动）

规格来源：设计方 q16 回复第二节与对齐后的六条修订（q17）。数据格式见 `policy-head-data.md`（抽取模块 `laplace/data/policy_dataset.py`）。
这一版只做模型、训练、NumPy 推理与自检；运行器（神经策略驱动整局）与在线策略梯度不在这一版。

## 1. 决策范围

策略头只管六类局外决策界面：`card_reward`、`map`、`rest_site`、`shop` / `fake_merchant`、`event`、`card_select`（仅 `inCombat == false`）。
规范化后合法动作 ≤ 1 的步不算损失、推理返回 None（`policy_features.is_policy_step` + 抽取模块的 `canon_legal`）。
其余界面走现有启发式，战斗走求解器。

## 2. 结构（`laplace/models/macro_policy.py`）

- 状态：复用估值头 v1.2 的 `MacroOracleNet.encode` → 聚合向量 z_s（d=128、3 层；含 8 维战斗遥测）。
  `--oracle-ckpt` 从估值头检查点初始化（词表原有各表须一致，新增三张动作表追加在后），`--freeze-encoder` 冻结。
- 候选动作（`laplace/models/policy_features.py`）：e_a = a_kind 嵌入（15 类，含 rest_leave） + 主干 entity_emb（牌 / 遗物 / 药水）
  + a_meta 嵌入（地图格类型、休息处选项、商店条目类别、选牌情境、替代项、事件选项序号 / 继续）+ a_event 嵌入（目录事件表）
  + [牌类动作] 主干的 card_type / rarity 嵌入与 c_proj(牌特征，与状态里的牌共用牌键表) + a_proj(12 维连续特征)，再 RMSNorm。
  连续特征：card_val / 5、牌组同名张数 / 3、升级次数、价格 / 300、价格 / 金币、买后余钱、地图从该格出发的可达子图 5 维摘要、
  休息处（生命比例、下一格是否首领、可升级牌比例）、跳过 / 离开时的牌组张数与金币、选项序号。
- 打分：logit = Linear(SiLU(Linear([e_a ‖ z_s])))；非法 / 补齐槽位 −1e9 后 log_softmax。
- 交叉注意力（Query = 候选动作，Key / Value = 状态 token 序列，一层、残差加回 e_a）做成 `--cross-attn`，缺省关，留作之后对照。

## 3. 损失（`laplace/train/train_macro_policy.py`）

| 项 | 数据 | 形式 | 缺省权 |
|---|---|---|---:|
| 行为克隆 BC | 束搜索胜局的决策步 | 交叉熵 × 去重权（抽取的 `dedup_weight`）×（分歧步及其后 3 步 2.5） | `--w-bc 1.0` |
| 成对偏好 | 同种子精确同状态分歧点，缺省只用胜对负（`--pairs win_vs_loss`） | −log σ(β(log π(a+) − log π(a−)))，β = 1 | `--w-pref 0.25` |
| 组内优势加权模仿 AWR | 同种子束搜索各局，A = clip((R − 均值) / (std + 1e-4), ±3)；回报全同整组跳过 | A > 0 的局：交叉熵 × A × 去重 × 分歧加权 | `--w-awr 1.0` |

- 成对权重保守：九组的分歧点按幕是 612 / 209 / 26，一胜一负 342 / 75 / 3，78 颗种子最早分歧在第 1 层（先古之民）。分开后两条轨迹的后续
  决策全都不同（出自不同开关组），胜负不能全归因于分歧那一步。验证指标按界面、按幕、按「界面@幕」分别报成对正确率，看信号是不是只在第一幕前几层。
- 同一（种子, 精确签名, 动作键）在 BC / AWR 里各只算一份（权按出现次数均分；抽取的 `dedup_weight` 已经做过一遍，这里是第二道保险，
  对 base 与 dedupT 这种逐步相同的两组尤其需要）。
- 回报 R 的战败部分在 beam4-defect2 / -fix 与贪心里缺残血项（记 0），跨来源不完全可比：AWR 只在同一颗种子内算。九组用 LKD 种子、
  其它来源种子不同，天然不会混组；今晚的新束搜索如果与九组共用种子，需要按来源分组（待补开关）。
- 贪心数据不进模仿损失；`--include-greedy-bc` 打开（权 0.25），缺省关。
- 切分：按种子（`splits.group_bucket % 5 == --val-fold`）；早停看验证分 = 胜局所选动作平均对数概率 + 成对正确率。
- 验证指标（`train_report.json` 的 history）：每类界面的所选动作 top-1 命中率、平均对数概率、成对「胜方动作概率 > 负方」比例；另有按幕的成对比例。

## 4. 与数据抽取的接口

训练主入口 `--policy-dir <policy_dataset 产物目录>`（可多次），读取由 `laplace/train/policy_data.py` 完成：
- 用 `samples.jsonl.gz`（`traj`、`step`、`line`、`legal`、`chosen`、`won`、`R`、`dedup_weight`、`sig.exact`、`act`、`floor`、`screen_class`）、
  `trajectories.jsonl`（`root`、`macro`、`source_kind`、`seed`）、`divergences.jsonl.gz`（`options` 里的 traj / step）、
  `pairs.jsonl.gz`（`pos` / `neg` 的 traj / step / action、`win_vs_loss`、`tie`）、`stats.json`（`roots`）。
- 完整观测按 `roots[root] / macro` 的第 `line` 行回查（只解析需要的行），用抽取模块的 `canon_legal` 规范化原始合法动作，要求与样本的 `legal`
  逐个相同（对不上的计 `legal_mismatch` 并跳过）；每个规范化动作取第一次出现的原始动作条目做特征。产物换机器后可用参数覆盖 roots（代码已留）。
- 遥测：样本没带 `x_tel`，暂时全 0。**待补**：抽取或回查时按 `search/oracle_tel.py` 从同局战斗日志算（口径与估值头一致）。
- 另有 `--records`（手造样例 / 测试用的平铺 jsonl，字段见训练脚本文件头）。

## 5. 门槛

纯策略单跑（不带束搜索）在留出集 `LHO-DEFECT-001..200` 上：硬门槛 ≥ 22%（偏精英贪心 13.7%），目标 30%。

## 6. 留出集护栏（`laplace/data/holdout.py`）

写死前缀 `LHO-`（比只拦 001..200 更保守）。训练脚本（策略头、估值头）、数据抽取入口（`macro_dataset.discover`，以及本训练脚本读
策略数据时）、采集计划生成（`collect/plan.py`，种子与前缀两道）命中即抛 `HoldoutError`；评测入口 `eval_macro_oracle` 要带 `--allow-holdout`
才放行。抽取模块 `policy_dataset.py` 本身还没接（另一位实现方的文件，留待合并后加一行 `holdout.check`）。

## 7. 导出与推理（`laplace/models/macro_policy_np.py`，不 import torch）

```
python -m laplace.models.macro_policy_np export --ckpt <训练输出>/policy.pt --out <前缀>   # 写 <前缀>.npz + <前缀>.json
```
```python
pol = NpMacroPolicy(<前缀>, catalog_data)
probs = pol.action_probs(obs, legal_actions, tel=None)      # 原始合法动作 → 等长概率；同义动作平分；非决策步 None
keys, probs = pol.canonical_probs(obs, legal_actions)      # 规范化动作键与概率
```
状态编码器的前向借 `NpMacroOracle.trunk`（与估值头同一份代码）；交叉注意力开关同样支持。测试：训练端与 NumPy 端对同一步的对数概率误差 < 1e-5。

## 8. 之后「策略当束搜索先验」的接线（只写设计，这一版不动 `expand.py`）

- 卡牌奖励（`expand.fork_candidates` 的 card_reward 分支）：现在按 `card_val` 取前 `card_fork_top` 张 + 跳过；改为按策略概率排序，展开前 K 名
  （K = card_fork_top，缺省 2），「跳过」若在策略前 K 内也展开；开关 `--policy-prior PATH --policy-topk K`，缺省关。
- 地图（`scoring.rank_map_options`）：现在是路线 DP 分 + 房型多样性；改为第一名取策略概率最高的格，其余名额保留「房型不同」的多样性规则。
- 休息处 / 事件 / 商店（`fork_candidates` 对应分支）：候选按策略概率排序后取前 `max_room_children`；商店仍按现有逐件购买的展开方式，
  只把每一步的买 / 离开排序换成策略概率。
- 在线累计遥测与估值头一样走节点的 `tel`（`search/oracle.py` 的 `extend_tel`）。

## 9. 自检（`tests/test_macro_policy.py`）

掩码与过滤（补齐槽位概率与梯度严格为 0、被过滤步贡献严格为 0）；优势对称与零方差；训练端 / 推理端对数概率一致（含交叉注意力）；
单种子一胜一负过拟合（分歧步胜方动作概率 > 0.95）；留出集护栏（含采集计划）。第五条监控曲线属于在线阶段，不在这一版。
