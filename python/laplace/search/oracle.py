"""束搜索里用局外估值头排序（`--oracle PATH --oracle-mode lin|full --oracle-blend w`，缺省关）。

- 只在给了 `--oracle` 时才 import 本模块的推理部分（NumPy）；缺省路径不加载任何模型。
- 每个束节点沿自己的分支累计战斗遥测：节点的 `tel` = 父节点的 `tel` + 本房间各场战斗的 `combat_record`（定义在
  `oracle_tel.py`，与训练 `data/macro_dataset.py` 同一份代码）；在地图界面时整条分支的战斗都已发生，等价于训练里
  「macro_step < 当前步」的口径。
- 每层去重前，对停在地图界面的候选：p = 模型的通关概率（来源固定 beam）；原 S_total 在本层候选里做最小-最大归一化到 [0, 1]
  （全相等时记 0.5）；排序用的总分 = (1 − w)·归一化 S_total + w·p，写回 `scores["total"]`，原值另存 `scores["v0_total"]`，
  p 存 `scores["oracle_p"]`。只影响按总分排的名额（total 小生境、total_fill 补位、按总分去重 / 并列的取舍）；
  生存 / 成长 / 节奏三项小生境仍按原分数（生存小生境名额保留作护栏）。终局分支（通关 / 战死）不重算。
"""
import time

from .oracle_tel import combat_record, telemetry_list  # noqa: F401  combat_record 供 expand.py 用
from .scoring import Cat, node_scores


def extend_tel(parent_tel, combats):
    """父分支的战斗记录 + 本房间的战斗（expand 产出的 combats 条目，各带 tel = combat_record(log)）。"""
    return list(parent_tel or []) + [c["tel"] for c in combats or [] if c.get("tel")]


class BeamOracle:
    def __init__(self, path, mode, blend, catalog_data):
        from ..models.macro_oracle_np import NpMacroOracle

        self.model = NpMacroOracle(path, catalog_data, mode)
        self.mode, self.blend = mode, float(blend)
        self.scat = Cat(catalog_data)
        self.ms = 0.0
        self.states = 0
        self.calls = 0

    def node_p(self, nodes):
        items = []
        for n in nodes:
            act = int(((n.obs or {}).get("run") or {}).get("act") or 1)
            items.append(self.model.encode(n.obs, node_scores(n.obs, self.scat), telemetry_list(n.tel or [], act)))
        return [float(x) for x in self.model.p_win(items)]

    def rescore(self, nodes):
        """nodes：本层停在地图界面的候选（都有 obs 与 scores）。就地改写 scores。"""
        if not nodes:
            return
        t0 = time.time()
        ps = self.node_p(nodes)
        self.ms += (time.time() - t0) * 1000
        self.states += len(nodes)
        self.calls += 1
        tot = [n.scores["total"] for n in nodes]
        lo, hi = min(tot), max(tot)
        for n, p, s in zip(nodes, ps, tot):
            norm = (s - lo) / (hi - lo) if hi > lo else 0.5
            n.scores["v0_total"] = s
            n.scores["oracle_p"] = p
            n.scores["total"] = (1.0 - self.blend) * norm + self.blend * p

    def stats(self):
        return {"mode": self.mode, "blend": self.blend, "states": self.states, "calls": self.calls, "infer_ms": round(self.ms, 1)}
