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
- 遥测：回查时从同局战斗日志（`X.macro.jsonl` → `X.combat.jsonl`）算，见第 7 节。
- 另有 `--records`（手造样例 / 测试用的平铺 jsonl，字段见训练脚本文件头）。

## 5. 门槛

纯策略单跑（不带束搜索）在留出集 `LHO-DEFECT-001..200` 上：硬门槛 ≥ 22%（偏精英贪心 13.7%），目标 30%。

## 6. 留出集护栏（`laplace/data/holdout.py`）

写死前缀 `LHO-`（比只拦 001..200 更保守）。命中即抛 `HoldoutError`、评测时显式放行：
- 训练：策略头（读数据时逐条）、估值头训练脚本；
- 数据抽取：`policy_dataset.build`（`--allow-holdout`）、`macro_dataset.discover`；
- 采样 / 采集：`host_client.runner --runs`（`--allow-holdout`）、`collect/plan.py` 计划生成（种子与前缀两道；评测计划写 `"allow_holdout": true`）；
- 评测：`eval_macro_oracle --allow-holdout`。各有单元测试。

## 7. 导出与推理（`laplace/models/policy_np.py`，不 import torch；全仓唯一的策略推理入口）

```
python -m laplace.models.policy_np export --ckpt <训练输出>/policy.pt --out <前缀>   # 写 <前缀>.npz + <前缀>.json
```
```python
scorer = load_policy(<前缀>, catalog=静态目录 dict)          # 运行器 policies/neural.py 的 load_scorer 调它
probs = scorer(obs, screen, keys, fields, tel=None)        # keys / fields = policy_dataset.decision_view 的规范化动作
```
- 返回与 keys 等长、和为 1 的原始概率（温度在采样端加）；非六类界面或单选步返回 None；确定性。
- 动作特征只用规范化字段（`policy_features.fields_to_action`），训练端与采样端同一条路径；状态编码器的前向借 `NpMacroOracle.trunk`。
- 战斗遥测：训练端回查观测时从同局战斗日志按 `search/oracle_tel.py` 算「当前步之前」的 8 维；采样端 `NeuralPolicy` 每打完一场战斗由
  runner 调 `observe_combat(combat_log)` 在线累计（`scorer.wants_tel = True` 时把遥测传进去）。两端同一份口径代码，测试在一局真实束搜索
  轨迹上逐步核对相等。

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

## 10. 端到端联调（2026-12-02，真宿主，经 runner 存档保护，1 个外壳，种子 E2E-DEFECT-01）

用九组 30 局训 1 轮的小策略头（带遥测）导出后，`Neural:<前缀>@tau=1#s=0` 跑整局：第一幕首领（第 17 层）战败，81 步，其中策略步 26
（选牌 8、地图 5、商店 4、休息处 4、选牌界面 3、事件 2），整局约 1.8 秒，推理总耗时 43 ms。同一命令再跑两遍：逐步日志除耗时字段（`ms`、战斗的
`t` / `segments` 里的耗时）与日志目录外逐字相同。`policy_dataset` 读回 26 个策略步、规范化对不上 0；把每个策略步喂给 PyTorch 模型重算
（温度 1），与日志 `extra.pol.logp` 的最大绝对误差 1.5e-7。`tau=0` 整局打到第 8 层（休息处与选牌界面各有 30 次重复选择触发了运行器的
防打转回退，说明这个没训好的模型在取最大时会反复选同一个不推进的动作）。单局只说明接通。

## 11. 明早命令

```
cd python
# 抽取（新束搜索 + 九组；只用束搜索做模仿）
python3 -m laplace.data.policy_dataset --out ../target/policy/<名字> --character DEFECT --workers 6 <新束搜索目录...> <九组目录>
# 训练（带 torch 的解释器；同时最多 2 个）
python -m laplace.train.train_macro_policy --policy-dir ../target/policy/<名字> --catalog <catalog-v2.json> \
    --oracle-ckpt <估值头训练目录>/member_fold0_boss.pt --out ../target/policy-model/v1 --epochs 25 --patience 4 --batch-size 128
# 导出
python -m laplace.models.policy_np export --ckpt ../target/policy-model/v1/policy.pt --out ../target/policy-model/v1-np
# 采样（需要 numpy；留出集评测加 --allow-holdout）
python -m laplace.host_client.runner --out <OUT> --runs DEFECT:<种子>,... --policy "Neural:<导出前缀绝对路径>@tau=1#s=0" --procs 3 \
    --catalog <catalog-v2.json>
```

## 12. 九组上的基线（2026-12-02，验证折 = 种子哈希第 0 折，8009 个胜局决策步、233 个胜对负成对；只看验证集）

编码器从 v12b 估值头第 1 折初始化，带遥测，跑到早停（patience 4）。所选动作 top-1 / 平均对数概率：

| 界面（验证步数） | 成对 0.25、不冻结（默认） | 成对 0、不冻结 | 成对 0.25、冻结编码器 |
|---|---|---|---|
| 全部（8009） | 0.665 / −0.767 | 0.695 / −0.736 | 0.672 / −0.772 |
| card_reward（2682） | 0.646 / −0.871 | 0.692 / −0.795 | 0.652 / −0.873 |
| map（1804） | 0.676 / −0.653 | 0.720 / −0.617 | 0.705 / −0.643 |
| event（1180） | 0.646 / −0.682 | 0.663 / −0.680 | 0.684 / −0.664 |
| rest_site（774） | 0.669 / −0.642 | 0.699 / −0.589 | 0.655 / −0.645 |
| shop（586） | 0.541 / −1.258 | 0.556 / −1.469 | 0.502 / −1.330 |
| card_select（983） | 0.788 / −0.595 | 0.774 / −0.543 | 0.768 / −0.627 |
| 最佳轮 / 总轮数 | 6 / 11 | 11 / 16 | 6 / 11 |

成对正确率（胜方动作概率 > 负方）：默认 0.644（第 1 幕 0.631 / 198 对，第 2 幕 0.688 / 32 对）；成对 0 为 0.627；冻结 0.644。
按界面（默认）：地图 0.96（25 对）、选牌 0.661（112）、事件 0.608（74）、休息处 0.318（22）。
读法：成对权重 0 的那版 top-1 / 对数概率都略好，但它多训了 5 轮（早停分里含成对正确率，两版停在不同轮），差距不能全算在成对损失上；
成对样本只有 233 对、第 3 幕 3 对，休息处的成对正确率低于 0.5。冻结编码器与不冻结在这批数据上差别不大。

## 13. 打转修复与第一次开发集单跑（2026-12-02）

打转：端到端联调里 `tau=0` 的 30 次重复是「休息处锻造 → 选牌界面 `card_select:cancel` → 回到休息处 → 再锻造」。`cancel` 是可取消选牌界面
（FromDeckForUpgrade / FromDeckForRemoval，`context.cancelable`）里的 `card_select_none`，只退回上一界面、状态不变；老师轨迹里可选 1 万多次、
从没选过，不是训练数据的问题，而是规范化把它当成正常候选。修法（`policy_dataset.is_undo`，训练端与采样端同一处）：从候选里去掉。
已有检查点是带着它训的（当作从没被选的候选），采样时去掉后其余概率重新归一化；重训后口径完全一致。

开发集 `LDV-DEFECT-001..100`，每种各 100 局（本机，3 个外壳，经 runner 存档保护，存档比对全部无差异）：

| 策略 | 通关 | 到 17 / 33 / 48 层 | 策略步 / 局 | 防打转回退 |
|---|---|---|---|---|
| GreedyElite | 17 | 79 / 49 / 32 | — | — |
| Balanced | 7 | 95 / 64 / 31 | — | — |
| base-p0 `tau=0` | 16 | 78 / 44 / 33 | 47.1 | 0 |
| base-p0 `tau=1#s=0` | 10 | 79 / 48 / 22 | 46.1 | 0 |
| base-p025 `tau=0` | 22 | 81 / 63 / 43 | 55.2 | 0 |

推理约 1.6 ms / 策略步。最明显的偏差：离开商店时平均剩 150~170 金币（GreedyElite 61、Balanced 45），每局购买 2.3~2.6 次（GreedyElite 3.3）。
100 颗种子、约 660 局胜局训的模型，只当第一次读数。

## 14. v1.1：商店机会成本、老师坏样本、早停口径、多检查点、选型脚本（2026-12-02）

- **新口径重抽**：九组用含「去掉可取消选牌的取消」的 `policy_dataset` 重抽到 `target/policy/knobs9-v2`（1317 局、95358 步；选牌界面平均候选
  13.02 → 12.45）。之前三个检查点的候选口径与此不同，不再沿用。
- **离店的机会成本**（`policy_features.shop_opportunity`，训练端、采样端、坏样本判定、商店指标共用）：给 `shop_leave` / `fake_merchant_leave`
  加 4 维（连续特征扩到 16 维的第 12~15 维）：货架上买得起的遗物数 / 2、买得起且 card_val ≥ 2.5 的牌数 / 3、是否买得起删牌、(48 − 层数) / 48。
  只看 stocked 的条目，价格 ≤ 当前金币算买得起。NumPy 导出与一致性测试照旧（形状由配置带过去）。
- **老师的坏离店样本**：「离店时 ≥ 200 金币且货架上有买得起的遗物」的 `shop_leave`。九组里 1140 步，占全部离店步 2535 的 45.0%。
  `--bad-leave mask`（缺省，这一步不算行为克隆与优势加权模仿损失）/ `down`（乘 `--bad-leave-weight`，缺省 0.25）/ `keep`。
- **早停**：验证分 = 成对正确率（胜对负）+ card_reward / map / event / rest_site 四类各自平均对数概率的平均；不含 shop。
- **检查点**：每次训练留最佳轮与其前两轮，`policy_ep<N>.pt` 并各自导出 `np_ep<N>.npz/.json`，`train_report.json` 的 `checkpoints` 列出；
  `policy.pt` 仍是最佳轮。
- **商店行为指标**（验证集，所有能离店的商店步）：策略给 `shop_leave` 的平均概率与老师实际离店率，分「买得起遗物」「什么都买不起」两种状态
  （`history[*].val._shop_leave`）。
- **选型脚本** `python -m laplace.eval.select_policy`：给一组导出前缀，在 `LDV-DEFECT-001..100`（`--n` 取前 n 颗）上各跑一个 `tau=0` 的
  runner 批，外加 GreedyElite，出表 `select.md` / `select.json`（通关、到 17 / 33 / 48 层、离店金币、每店购买次数、与 GreedyElite 同种子配对）。
  ```
  python -m laplace.eval.select_policy --out ../target/policy-select/<名字> --catalog <catalog-v2.json> --procs 3 \
      --model p010e9=<训练输出>/np_ep9 --model p010e8=<训练输出>/np_ep8 ...
  python -m laplace.eval.select_policy --out ../target/policy-select/<名字> --report-only --model p010e9=... # 只重出表
  ```
  冒烟：2 颗种子、1 个外壳，经 runner 存档保护（比对无差异），能跑通出表。

**九组重训（新口径 + 离店特征 + 坏离店掩掉，验证折同第 12 节；top-1 / 平均对数概率）**

| 界面 | 成对 0.1 | 成对 0.25 | 成对 0.5 |
|---|---|---|---|
| 全部 | 0.675 / −0.768 | 0.669 / −0.775 | 0.625 / −0.877 |
| card_reward | 0.672 / −0.815 | 0.672 / −0.840 | 0.617 / −0.894 |
| map | 0.688 / −0.648 | 0.721 / −0.631 | 0.683 / −0.689 |
| event | 0.663 / −0.660 | 0.631 / −0.695 | 0.653 / −0.733 |
| rest_site | 0.672 / −0.619 | 0.615 / −0.656 | 0.549 / −0.735 |
| shop | 0.449 / −1.787 | 0.410 / −1.664 | 0.372 / −2.022 |
| card_select | 0.812 / −0.502 | 0.809 / −0.518 | 0.716 / −0.776 |
| 成对正确率（全部 233 / 第 1 幕 198 / 第 2 幕 32） | 0.618 / 0.626 / 0.594 | 0.614 / 0.606 / 0.688 | 0.652 / 0.652 / 0.719 |
| 成对按界面（选牌 112 / 事件 74 / 地图 25 / 休息处 22） | 0.607 / 0.527 / 0.960 / 0.591 | 0.661 / 0.514 / 0.920 / 0.364 | 0.607 / 0.743 / 0.760 / 0.455 |
| 最佳轮 / 总轮数（留下的检查点） | 8 / 13（ep6~8） | 5 / 10（ep3~5） | 2 / 7（ep0~2） |

商店行为（验证集能离店的商店步；策略给离店的平均概率 vs 老师实际离店率）：「买得起遗物」974 步：0.048 / 0.045 / 0.015 vs 老师 0.241；
「买不起任何遗物」345 步：0.516 / 0.606 / 0.504 vs 老师 0.501。「什么都买不起」的商店步在样本里不存在（只剩离店一个合法动作，规范化后单选被过滤）。
读法：掩码加离店特征把「有遗物买得起还离店」的倾向从老师的 24% 压到 1.5%~5%，「买不起遗物」时与老师持平；shop 的 top-1 因此下降（学的不再是老师的离店）。
成对 0.5 在第 2 轮就早停（早停分里成对正确率占一半，成对权重大时它先涨后掉），其余界面明显变差；0.1 与 0.25 接近。只看验证集，选型要在开发集上实打。
