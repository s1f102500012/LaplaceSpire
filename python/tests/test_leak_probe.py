"""漏杀率诊断（search/leak_probe.py、search/leak_report.py）：探测层取法、开关缺省关、续打用的房内配置、汇总口径。
不起外壳、不加载模型。"""
import json
import os
import tempfile
import unittest

from laplace.search import leak_probe as LP
from laplace.search import leak_report as LR
from laplace.search.beam import BeamConfig, actor_kw
from laplace.search.expand import RoomCfg


class PickerTest(unittest.TestCase):
    def test_parse(self):
        self.assertIsNone(LP.parse_floors(None))
        self.assertEqual(LP.parse_floors("24,8,8"), [8, 24])
        with self.assertRaises(ValueError):
            LP.parse_floors("0")

    def test_first_layer_with_prune_same_act(self):
        p = LP.ProbePicker([8, 24])
        self.assertEqual(p.step(7, 1, 2), [])
        self.assertEqual(p.step(8, 1, 0), [])        # ≥8 但没有淘汰：顺延
        self.assertEqual(p.step(9, 1, 1), [8])
        self.assertEqual(p.step(10, 1, 3), [])       # 每个 F 只探测一次
        self.assertEqual(p.done, {8: 9})

    def test_skip_when_act_changes_and_shared_layer(self):
        p = LP.ProbePicker([15, 16])
        self.assertEqual(p.step(16, 1, 0), [])
        self.assertEqual(p.step(17, 2, 4), [])       # 换幕了还没遇到：放弃，不跨幕顺延
        self.assertEqual(p.done, {15: "skipped", 16: "skipped"})
        q = LP.ProbePicker([8, 9])
        self.assertEqual(q.step(10, 1, 1), [8, 9])   # 落在同一层：探测一次、两个标签


class SingleValueModel:
    """假打分函数：≥ 2 个动作时同 PolicyScorer.probs_value；value_single 只在被调用时记一次。"""

    def __init__(self):
        self.single_calls = []

    def probs_value(self, obs, screen, keys, fields, tel=None):
        if len(keys) < 2:
            return None, None
        return [1.0 / len(keys)] * len(keys), 0.7

    def value_single(self, obs, fields, tel=None):
        self.single_calls.append([f.get("col") for f in fields])
        return 0.3


def map_resp(coords):
    legal = [{"kind": "map", "col": c, "row": 5, "pointType": "Monster", "key": f"map:{c},5"} for c in coords]
    return {"screen": "map", "legal_actions": legal,
            "observation": {"run": {"act": 1, "floor": 6}, "player": {"hp": 50, "maxHp": 70, "deck": []}, "screen": {}}}


class ValueSingleTest(unittest.TestCase):
    def test_single_map_option_gets_value_without_touching_rank_path(self):
        from laplace.search import policy_actor as PA
        m = SingleValueModel()
        pol = PA.new_actor(m, {"cards": [], "relics": [], "potions": []}, "S1")
        self.assertIsNone(PA.probe(pol, map_resp([2])))          # 只剩一格：策略不接手，排序用的 V 仍为空
        self.assertEqual(PA.value_single(pol, map_resp([2])), 0.3)
        self.assertEqual(m.single_calls, [[2]])
        self.assertIsNone(PA.value_single(pol, map_resp([2, 4])))  # ≥ 2 格不走这条
        self.assertEqual(sum(pol.seen.values()), 0)                # 不改策略状态
        resp = map_resp([2])
        resp["screen"] = "combat"
        self.assertIsNone(PA.value_single(pol, resp))

    def test_candidate_rec_v_full(self):
        from types import SimpleNamespace
        n = SimpleNamespace(rank_info=None, cum_logp=-1.0, n_pol=2, branch_id="b", parent_id="p", niche="mix", prune_reason=None,
                            dup_of=None, value=None, value_single=0.25, scores={"total": 3.0}, state_after={"hp": 9},
                            map_room_type="Monster")
        r = LP.candidate_rec(n, "survivor", None)
        self.assertEqual((r["value"], r["value_single"], r["v_full"], r["avg_logp"]), (None, 0.25, 0.25, -0.5))
        n.value = 0.9
        self.assertEqual(LP.candidate_rec(n, "survivor", None)["v_full"], 0.9)


class SwitchTest(unittest.TestCase):
    def test_default_off(self):
        self.assertEqual(BeamConfig().knobs(), {})
        self.assertEqual(BeamConfig(policy_actor="x").knobs(), {"policy_actor": "x"})
        self.assertEqual(BeamConfig(policy_actor="x", probe_floors=[8]).knobs(), {"policy_actor": "x", "probe_floors": [8]})
        with self.assertRaises(ValueError):
            BeamConfig(probe_floors=[8])

    def test_probe_roomcfg_is_pass0(self):
        # 续打的房内配置 = 第 0 趟（--beam 1 --no-fork --policy-actor，不开门控）的 RoomCfg，即使主搜索开了门控
        cfg = BeamConfig(policy_actor="ck", policy_gate=0.2, policy_rank=True, budget_by_act=True, probe_floors=[8])
        p0 = BeamConfig(beam_width=1, policy_actor="ck", no_fork=True)
        want = RoomCfg(max_room_children=1, card_reward_fork=False, event_cap=2, preset=p0.preset, game_mode="Dread",
                       rest_heal_below=p0.rest_heal_below, card_fork_top=p0.card_fork_top, enchant_bonus=p0.enchant_bonus,
                       card_fork_keep_skip=p0.card_fork_keep_skip, shop_mode=p0.shop_mode, rest_heal_mid=p0.rest_heal_mid,
                       rest_heal_preboss=p0.rest_heal_preboss, policy_prior=p0.policy_prior, policy_topk=p0.policy_topk,
                       **actor_kw(p0))
        self.assertEqual(LP.probe_room_cfg(cfg, "Dread").to_dict(), want.to_dict())


def row(seed, depth, act, bid, keep, won, floor=49, mix=0.0, value=0.0, s_total=0.0, avg_logp=0.0):
    return {"seed": seed, "character": "DEFECT", "depth": depth, "floor": 9, "act": act, "probe_tags": [8], "n_candidates": 0,
            "b_kept": 0, "branch_id": bid, "keep": keep, "niche": "mix" if keep == "survivor" else None,
            "mix": None if keep == "dedup" else mix, "value": value, "s_total": s_total, "avg_logp": avg_logp, "cum_logp": avg_logp,
            "rollout": {"status": "won" if won else "dead", "won": won, "act": 3 if won else 1, "floor": floor if not won else 49,
                        "probe_solves": 5}}


class ReportTest(unittest.TestCase):
    def test_leak_classes_and_pairs(self):
        with tempfile.TemporaryDirectory() as d:
            def put(seed, won, rows):
                sd = os.path.join(d, f"s-{seed}", "Dread", "DEFECT", seed)   # 一颗种子一个 --out 子目录（并行批次）
                os.makedirs(sd)
                with open(os.path.join(sd, "summary.json"), "w") as f:
                    json.dump({"character": "DEFECT", "seed": seed, "won": won, "best_floor": 49 if won else 30,
                               "leak_probe": {"probe_solves": 10, "picked": {"8": 9}}}, f)
                with open(os.path.join(sd, "leak_probes.jsonl"), "w") as f:
                    for r in rows:
                        f.write(json.dumps(r) + "\n")
            # S1：幸存者也能通关 → a；束通关
            put("S1", True, [row("S1", 9, 1, "x", "survivor", True, mix=1.0, value=2.0),
                             row("S1", 9, 1, "y", "beam_cut", True, mix=0.5, value=1.0),
                             row("S1", 9, 1, "z", "beam_cut", False, floor=20, mix=0.1, value=3.0)])
            # S2：幸存者都不能通关、去重淘汰的能 → b（只算按分淘汰的不算）；束没通关 → c
            put("S2", False, [row("S2", 9, 1, "x", "survivor", False, floor=12, mix=1.0, value=1.0),
                              row("S2", 9, 1, "y", "dedup", True, value=2.0)])
            rep = LR.summarize(LR.load(d))
        lk = rep["leak"]["1"]
        self.assertEqual((lk["n_leak_any"], lk["n_a"], lk["n_b"], lk["n_c"]), (2, 1, 1, 1))
        self.assertEqual((lk["n_cut_leak_any"], lk["n_cut_a"], lk["n_cut_b"], lk["n_cut_c"]), (1, 1, 0, 0))
        pw = rep["pairs"]["win"]["1"]
        # 结局不同的对：S1 (x,z) (y,z)；S2 (x,y)。混合分：S1 两对都对，S2 的 y 没有混合分 → 2 对全对
        self.assertEqual(pw["mix"], {"n_pairs": 2, "correct": 2, "ties": 0, "acc": 1.0})
        # V：S1 (x=2 vs z=3) 错、(y=1 vs z=3) 错；S2 (y=2 vs x=1) 对 → 1/3
        self.assertEqual((pw["value"]["n_pairs"], pw["value"]["correct"]), (3, 1))
        # S_total 全 0 → 全同分，记半对
        self.assertEqual(pw["s_total"]["acc"], 0.5)
        # 塑形回报版：S1 的 x/y 同为通关不比，与通关版对数相同
        self.assertEqual(rep["pairs"]["shaped"]["1"]["value"]["n_pairs"], 3)
        g = rep["greedy_vs_beam"]["1"]
        self.assertEqual((g["beam_won_survivor_won"], g["beam_lost_none"]), (1, 1))
        self.assertIn("真漏杀", LR.render_md(rep))


if __name__ == "__main__":
    unittest.main()
