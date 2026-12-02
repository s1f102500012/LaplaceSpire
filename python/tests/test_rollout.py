"""续跑对比 v0 的单元测试（不起外壳）。在 python/ 目录下：python3 -m unittest tests.test_rollout

抽样规则（候选、定序、确定性）、选项截断、终点打分、分化判定、成对导出与汇总、断点续跑的原始记录读取、跳过卡牌奖励的签名跟踪。
束搜索的分支记录是从 smoke-final 产物里截取字段后手写的最小样本。
"""
import json
import os
import random
import tempfile
import unittest

from laplace.search import rollout as R


def br(bid, parent, depth, map_action, room_type, actions, decisions, act_before, floor_before, act_floor_before):
    return {"branch_id": bid, "parent_id": parent, "depth": depth, "map_action": map_action, "map_room_type": room_type,
            "room_actions": actions, "room_decisions": decisions,
            "state_before": None if depth == 0 else {"act": act_before, "floor": floor_before, "actFloor": act_floor_before},
            "state_after": {"act": act_before or 1, "floor": (floor_before or 0) + 1}}


def rd(screen, step, legal, chosen, cands=None, cand=None):
    return {"screen": screen, "step": step, "legal_keys": legal, "candidates": cands or legal, "heuristic_scores": {},
            "chosen_key": chosen, "chosen_candidate": cand if cand is not None else chosen, "mode": "first", "branched": True}


NEOW = ["event:0:NEOW.pages.INITIAL.options.A", "event:1:NEOW.pages.INITIAL.options.B", "event:2:NEOW.pages.INITIAL.options.C"]
CR = ["card_reward:pick:0:X", "card_reward:pick:1:Y", "card_reward:pick:2:Z", "card_reward:alt:Skip"]


def sample_run():
    chain = [
        br("0-0-0", None, 0, None, None, [NEOW[0], "reward:take:0:relic"], [rd("event", 0, NEOW, NEOW[0])], None, None, None),
        br("1-0-0", "0-0-0", 1, "map:5,1", "Monster", ["map:5,1", "combat:solve", "reward:take:0:gold", "reward:take:1:card", CR[0]],
           [rd("card_reward", 4, CR, CR[0], cands=[CR[0], CR[1], CR[3]])], 1, 1, 1),
        br("2-0-0", "1-0-0", 2, "map:5,2", "RestSite", ["map:5,2", "rest:1:SMITH", "card_select:pick:3:X", "rest:leave"],
           [rd("rest_site", 1, ["rest:0:HEAL", "rest:1:SMITH"], "rest:1:SMITH")], 1, 2, 2),
        br("3-0-0", "2-0-0", 3, "map:4,3", "Shop", ["map:4,3", "shop:buy:7:R", "shop:leave"],
           [rd("shop", 1, ["shop:buy:7:R", "shop:leave"], "shop:buy:7:R", cands=["@shop:buy", "@shop:remove"], cand="@shop:buy")], 1, 3, 3),
        # 换幕先古之民（第二幕本幕层 0）+ 开战选牌（不做）
        br("4-0-0", "3-0-0", 4, "map:3,0", "Event", ["map:3,0", "event:0:TEZ.pages.INITIAL.options.Q"],
           [rd("event", 1, ["event:0:TEZ.pages.INITIAL.options.Q", "event:1:TEZ.pages.INITIAL.options.W"], "event:0:TEZ.pages.INITIAL.options.Q"),
            rd("card_select", 2, ["card_select:pick:0:A", "card_select:pick:1:B"], "card_select:pick:0:A")], 2, 17, 0),
        br("5-0-0", "4-0-0", 5, "map:2,1", "Event", ["map:2,1", "event:1:LOST.pages.INITIAL.options.Y"],
           [rd("event", 1, ["event:0:LOST.pages.INITIAL.options.X", "event:1:LOST.pages.INITIAL.options.Y"], "event:1:LOST.pages.INITIAL.options.Y")], 3, 34, 1),
    ]
    layers = [{"depth": n["depth"], "map_cap": 2, "survivors": [n], "won": [], "pruned": []} for n in chain]
    # 第 2 层：父 1-0-0 展开了两个地图动作；第 3 层只展开了一个（单出口）
    layers[2]["pruned"].append({"branch_id": "2-1-0", "parent_id": "1-0-0", "map_action": "map:6,2"})
    layers[1]["pruned"].append({"branch_id": "1-1-0", "parent_id": "0-0-0", "map_action": "map:6,1"})
    layers[5]["pruned"].append({"branch_id": "5-1-0", "parent_id": "4-0-0", "map_action": "map:3,1"})
    return {"key": "Standard/IRONCLAD/S1", "seed": "S1", "character": "IRONCLAD", "game_mode": "Standard", "ascension": 10,
            "chain": R.chain_from_layers(layers, "5-0-0"), "layers": layers, "snapshots": {d: {"d": d} for d in range(5)}, "dir": "/x"}


class CandidateTest(unittest.TestCase):
    def test_chain_and_fanout(self):
        run = sample_run()
        self.assertEqual([n["branch_id"] for n in run["chain"]], ["0-0-0", "1-0-0", "2-0-0", "3-0-0", "4-0-0", "5-0-0"])
        self.assertEqual(R.map_fanout(run["layers"], "1-0-0", 2), 2)
        self.assertEqual(R.map_fanout(run["layers"], "2-0-0", 3), 1)

    def test_candidates(self):
        c = {x["point_id"]: x for x in R.candidates(sample_run())}
        # 地图：第 1、2、5 层有两个出口；第 3、4 层单出口不进候选
        self.assertEqual(sorted(k for k in c if k.startswith("map")), ["map@d1", "map@d2", "map@d5"])
        self.assertEqual(c["map@d2"]["snap_depth"], 1)
        self.assertEqual(c["map@d2"]["beam_choice"], "map:5,2")
        self.assertEqual(c["ancient@d0s0"]["snap_depth"], None)
        self.assertEqual(c["ancient@d0s0"]["prefix"], [])
        self.assertEqual(c["card_reward@d1s4"]["prefix"], ["map:5,1", "combat:solve", "reward:take:0:gold", "reward:take:1:card"])
        self.assertEqual(c["card_reward@d1s4"]["snap_depth"], 0)
        self.assertEqual(c["shop@d3s1"]["beam_choice"], "@buy")
        self.assertIn("ancient@d4s1", c)                 # 本幕层 0 的事件 = 换幕先古之民
        self.assertIn("event@d5s1", c)
        self.assertFalse(any(k.startswith("card_select") for k in c))
        self.assertEqual(c["event@d5s1"]["act"], 3)

    def test_order_deterministic_and_covering(self):
        run = sample_run()
        a = [x["point_id"] for x in R.order_candidates(R.candidates(run), run["seed"], run["character"])]
        cs = R.candidates(run)
        random.Random(7).shuffle(cs)
        b = [x["point_id"] for x in R.order_candidates(cs, run["seed"], run["character"])]
        self.assertEqual(a, b)
        self.assertEqual(a[0], "ancient@d0s0")
        self.assertEqual(len(a), len(set(a)))
        self.assertEqual(len(a), len(R.candidates(run)))
        first = R.order_candidates(R.candidates(run), run["seed"], run["character"])[:7]
        kinds = [x["kind"] for x in first]
        for k in ("ancient", "map", "card_reward", "rest", "shop", "event"):
            self.assertIn(k, kinds)
        self.assertEqual({x["act"] for x in first}, {1, 2, 3})
        # 地图候选在第 1、2、5 层（幕 1、1、3）：第一个地图点应选到所在幕已选次数最少的（第三幕）
        self.assertEqual(next(x for x in first if x["kind"] == "map")["point_id"], "map@d5")

    def test_order_depends_on_seed_only_via_hash(self):
        run = sample_run()
        a = [x["point_id"] for x in R.order_candidates(R.candidates(run), "S1", "IRONCLAD")]
        b = [x["point_id"] for x in R.order_candidates(R.candidates(run), "S1", "IRONCLAD")]
        self.assertEqual(a, b)


class OptionTest(unittest.TestCase):
    def test_priority_and_cap(self):
        legal = [{"key": k, "kind": "card_reward_pick" if "pick" in k else "card_reward_alt"} for k in CR]
        keys, total = R.option_list("card_reward", legal, CR[2], CR[3], [CR[0], CR[1]], cap=3)
        self.assertEqual(keys, [CR[2], CR[3], CR[0]])
        self.assertEqual(total, 4)

    def test_kind_filter_and_shop(self):
        legal = [{"key": "rest:0:HEAL", "kind": "rest"}, {"key": "rest:1:SMITH", "kind": "rest"}, {"key": "x", "kind": "other"}]
        keys, total = R.option_list("rest", legal, "rest:1:SMITH", "rest:0:HEAL", [], cap=4)
        self.assertEqual(keys, ["rest:1:SMITH", "rest:0:HEAL"])
        self.assertEqual(total, 2)
        keys, total = R.option_list("shop", [], "@buy", "@policy", [], cap=4)
        self.assertEqual(keys, ["@buy", "@policy", "@remove", "@leave"])
        keys, _ = R.option_list("map", [{"key": "map:1,1", "kind": "map"}], "map:1,1", "map:1,1", [], cap=4)
        self.assertEqual(keys, ["map:1,1"])


def res(status, hp=0, mhp=80, pot=0, gold=0, relics=3, start=10, end=17):
    return {"status": status, "hp": hp, "maxHp": mhp, "potions": pot, "gold": gold, "relics": relics, "start_floor": start, "end_floor": end}


class ScoreTest(unittest.TestCase):
    def test_terminal_score(self):
        w = R.SCORE_WEIGHTS
        s = R.terminal_score(res("passed_boss", hp=40, pot=1, gold=100))
        self.assertAlmostEqual(s, w["pass"] + w["hp_frac"] * 0.5 + w["hp"] * 40 + w["potion"] + w["gold"] * 100 + w["relic"] * 3 + w["floor"] * 7)
        self.assertAlmostEqual(R.terminal_score(res("dead", hp=0, pot=2, end=13)), w["floor"] * 3)
        self.assertIsNone(R.terminal_score(res("aborted")))
        self.assertIsNone(R.terminal_score(res("failed")))
        self.assertGreater(R.terminal_score(res("won", hp=1)), R.terminal_score(res("dead", end=60)))
        self.assertAlmostEqual(R.terminal_score(res("won", hp=0), weights={"pass": 0, "floor": 0, "relic": 0}), 0.0)


def opt(key, result, beam=False, pol=False, eq=None):
    o = {"key": key, "result": result, "beam_choice": beam, "policy_choice": pol}
    if eq:
        o["equivalent_to"] = eq
    return o


def dec(options, kind="card_reward", act=1, point="card_reward@d1s4", policy="Balanced", run="Standard/IRONCLAD/S1"):
    return {"run": run, "policy": policy, "point_id": point, "kind": kind, "act": act, "floor": 5, "status": "ok", "order": 1,
            "options": options}


class DivergenceTest(unittest.TestCase):
    def test_outcome_flip(self):
        d = dec([opt("a", res("dead"), beam=True), opt("b", res("passed_boss", hp=10), pol=True), opt("c", res("dead", end=12))])
        pairs = R.judge_decision(d, score="v0")
        self.assertTrue(d["divergence"]["any"])
        self.assertTrue(d["divergence"]["outcome"])
        self.assertEqual(len(pairs), 2)                     # b>a、b>c；a、c 都死不成对
        self.assertTrue(all(p["better"] == "b" and p["gap"] == "outcome" for p in pairs))
        self.assertEqual(d["divergence"]["best"], "b")
        self.assertFalse(d["divergence"]["beam_choice_is_best"])
        self.assertTrue(d["divergence"]["policy_choice_is_best"])
        self.assertTrue(d["divergence"]["outcome_robust"])          # 活下来的 10/80 = 12.5% ≥ 10%
        d = dec([opt("a", res("dead")), opt("b", res("won", hp=3))])
        R.judge_decision(d, score="v0")
        self.assertTrue(d["divergence"]["outcome"])
        self.assertFalse(d["divergence"]["outcome_robust"])         # 残血险胜不算稳健

    def test_margin(self):
        d = dec([opt("a", res("passed_boss", hp=70)), opt("b", res("passed_boss", hp=40))])
        pairs = R.judge_decision(d, margin=75, score="v0")
        self.assertEqual([(p["better"], p["gap"]) for p in pairs], [("a", "margin")])   # 300·30/80 + 30 = 142.5
        d = dec([opt("a", res("passed_boss", hp=45)), opt("b", res("passed_boss", hp=40))])
        self.assertEqual(R.judge_decision(d, margin=75, score="v0"), [])
        self.assertFalse(d["divergence"]["any"])
        self.assertEqual(d["divergence"]["statuses"], ["passed_boss"])

    def test_all_dead_and_excluded(self):
        d = dec([opt("a", res("dead", end=11)), opt("b", res("dead", end=16))])
        self.assertEqual(R.judge_decision(d, score="v0"), [])
        self.assertEqual(d["divergence"]["statuses"], ["dead"])
        # 等价选项与中止的选项不参与成对
        d = dec([opt("a", res("passed_boss", hp=50)), opt("a2", res("passed_boss", hp=50), eq="a"),
                 opt("b", res("aborted")), opt("c", {"status": "failed"})])
        self.assertEqual(R.judge_decision(d, score="v0"), [])
        self.assertEqual(d["divergence"]["valid_options"], 1)

    def test_tie_order(self):
        d = dec([opt("a", res("passed_boss", hp=0)), opt("b", res("dead"))])
        p = R.judge_decision(d, score="v0")
        self.assertEqual(p[0]["better"], "a")


def _read(p):
    with open(p) as f:
        return f.read()


class ExportTest(unittest.TestCase):
    def test_export_and_resume(self):
        with tempfile.TemporaryDirectory() as td:
            rows = [
                dict(dec([opt("a", res("dead")), opt("b", res("passed_boss", hp=30))], point="p1"), order=0,
                     timing={"wall_s": 10.0, "option_wall_s": [4.0, 6.0]}),
                dict(dec([opt("a", res("dead")), opt("b", res("dead"))], kind="map", act=2, point="p2"), order=1,
                     timing={"wall_s": 8.0, "option_wall_s": [3.0, 5.0]}),
                dict(dec([], point="p3"), order=2, status="skipped", skip_reason="single_option", timing={"wall_s": 0.1}),
            ]
            with open(os.path.join(td, "decisions.raw.jsonl"), "w") as f:
                for r in rows:
                    f.write(json.dumps(r) + "\n")
                f.write('{"run": "半行')                     # 中途被杀留下的坏行
            self.assertEqual(len(R.read_raw(os.path.join(td, "decisions.raw.jsonl"))), 3)
            summ, tsum = R.export(td)
            self.assertEqual(summ["decisions_ok"], 2)
            self.assertEqual(summ["divergent"], 1)
            self.assertEqual(summ["divergent_rate"], 0.5)
            self.assertEqual(summ["by_kind"]["card_reward"]["rate"], 1.0)
            self.assertEqual(summ["by_act"]["2"]["divergent"], 0)
            self.assertEqual(summ["skipped"], {"single_option": 1})
            self.assertEqual(summ["pairs"], 1)
            self.assertEqual(tsum["per_decision_mean_s"], 9.0)
            self.assertEqual(tsum["per_rollout_mean_s"], 4.5)
            dl = _read(os.path.join(td, "export", "decisions.jsonl"))
            self.assertNotIn("wall_s", dl)                 # 耗时不进导出的决策点记录（确定性比较用）
            first = _read(os.path.join(td, "export", "pairs.jsonl"))
            R.export(td)
            self.assertEqual(first, _read(os.path.join(td, "export", "pairs.jsonl")))


class TrackerTest(unittest.TestCase):
    def test_skip_signature(self):
        obs = {"run": {"floor": 7}, "screen": {"depth": 0, "rewards": [{"kind": "gold"}, {"kind": "card", "cards": [{"id": "X"}, {"id": "Y"}]}]}}
        resp = {"screen": "rewards", "observation": obs,
                "legal_actions": [{"key": "reward:take:1:card", "kind": "reward_take", "rewardKind": "card", "index": 1}]}
        t = R.SkipTracker()
        t.see(resp, "reward:take:1:card")
        t.see({"screen": "card_reward"}, "card_reward:alt:Skip")
        self.assertEqual(t.skipped, {(7, 0, 1, ("X", "Y"))})

        class P:
            card_skipped = set()
        p = P()
        t.apply(p)
        self.assertIn((7, 0, 1, ("X", "Y")), p.card_skipped)

    def test_fingerprint_ignores_volatile(self):
        a = {"runId": "r1", "step": 3, "save": {"t": 1}, "player": {"hp": 5}}
        b = {"runId": "r2", "step": 9, "save": {"t": 2}, "player": {"hp": 5}}
        c = {"runId": "r2", "step": 9, "player": {"hp": 6}}
        self.assertEqual(R.obs_fingerprint(a), R.obs_fingerprint(b))
        self.assertNotEqual(R.obs_fingerprint(a), R.obs_fingerprint(c))


class ScoreV1Test(unittest.TestCase):
    """设计方第 1 节的三个自检数（route-followup-3.md）：差一刀没打死首领 ≈ 94.2、1 血险胜 ≈ 103.0、半血打赢 ≈ 128.0。"""

    def boss_death(self, rem):
        r = res("dead", end=17, start=5)
        r["death"] = {"act": 1, "floor": 17, "room_type": "Boss"}
        r["boss_rem_hp_frac"] = rem
        return r

    def test_self_check_numbers(self):
        # 差一刀：死在首领战、首领剩 5%，推进比例 1 → 80 + 15·0.95 = 94.25
        self.assertAlmostEqual(R.terminal_score_v1(self.boss_death(0.05), 5), 94.25)
        # 半血打赢（不计药水遗物金币）：100 + 45·0.5^0.7 = 127.70
        self.assertAlmostEqual(R.terminal_score_v1(res("passed_boss", hp=40, mhp=80, relics=0), 5), 127.7007, places=3)
        # 1 血险胜：只算生命项时 100 + 45·(1/80)^0.7 = 102.09（设计方的 103.0 要最大生命约 48 或另带约 0.9 分的药水 / 金币）
        one = R.terminal_score_v1(res("passed_boss", hp=1, mhp=80, relics=0), 5)
        self.assertAlmostEqual(one, 102.0944, places=3)
        self.assertAlmostEqual(R.terminal_score_v1(res("passed_boss", hp=1, mhp=48, relics=0), 5), 103.0, delta=0.05)
        # 刀口翻转的成对权重 ≈ 0.22（Δ = 8.8 时 0.2112）、稳健翻转 1.0
        self.assertAlmostEqual(R.pair_weight_v1(8.8, False), 0.2112)
        self.assertEqual(R.pair_weight_v1(33.8, True), 1.0)
        self.assertEqual(R.pair_weight_v1(12.0, True), 0.48)

    def test_progress_and_default(self):
        r = res("dead", end=12, start=5)
        r["death"] = {"act": 1, "floor": 12, "room_type": "Monster"}
        self.assertAlmostEqual(R.terminal_score_v1(r, 5), 80.0 * 7 / 12, places=3)       # 第一幕首领第 17 层
        b = self.boss_death(None)
        self.assertEqual(R.terminal_score_v1(b, 5), 87.5)                               # 读不到首领余血按 0.5
        self.assertAlmostEqual(R.terminal_score_v1(res("won", hp=40, mhp=80, end=49), 40), 120 + 25 * 0.5 ** 0.7, places=3)
        self.assertIsNone(R.terminal_score_v1(res("aborted"), 5))
        # 价值表：有 ID 时按 W_P / W_R 查稀有度
        cat = {"potions": [{"id": "P1", "rarity": "Rare"}], "relics": [{"id": "R1", "rarity": "Boss"}, {"id": "R2", "rarity": "Starter"}]}
        x = res("passed_boss", hp=80, mhp=80, pot=1, relics=2)
        x.update(potion_ids=["P1"], relic_ids=["R1", "R2"])
        self.assertEqual(R.potion_relic_values(x, cat)[:2], (10.0, 18.0))
        self.assertEqual(R.potion_relic_values(x, None), (R.V1_POTION_FALLBACK, 2 * R.V1_RELIC_FALLBACK, "count"))

    def test_soft_and_list_weight(self):
        self.assertEqual(R.list_weight_v1([87.5, 87.5, 87.5]), 0.0)                     # 全死同分
        self.assertEqual(R.list_weight_v1([87.5, 128.0]), 0.81)                          # (128 − 107.75) / 25
        self.assertEqual(R.list_weight_v1([100.0, 110.0, 160.0]), 1.0)
        sm = R.soft_target([120.0, 108.0])
        self.assertAlmostEqual(sum(sm), 1.0, places=5)
        self.assertAlmostEqual(sm[0] / sm[1], 2.718282, places=3)                        # 差 12 = 一个 e 倍

    def test_judge_v1(self):
        d = dec([opt("a", self.boss_death(0.05)), opt("b", res("passed_boss", hp=1, mhp=80, relics=3)),
                 opt("c", res("passed_boss", hp=40, mhp=80, relics=3), beam=True), opt("d", res("aborted"))])
        d["state"] = {"relics": ["R1", "R2", "R3"], "potions": [None, None], "gold": 0}           # 决策点：3 件遗物
        old = R.V1_VALUES
        R.V1_VALUES = "delta"                                                            # 增量口径：遗物项作差为 0
        try:
            pairs = R.judge_decision(d)
        finally:
            R.V1_VALUES = old                                                      # 缺省 v1、阈值 6
        got = {(p["better"], p["worse"]): (p["gap"], p["weight"], p["robust_flip"]) for p in pairs}
        self.assertEqual(set(got), {("b", "a"), ("c", "a"), ("c", "b")})
        self.assertEqual(got[("b", "a")][0], "outcome")
        self.assertFalse(got[("b", "a")][2])                                             # 1 血 < 10%：刀口翻转
        self.assertLess(got[("b", "a")][1], 0.3)
        self.assertEqual(got[("c", "a")][1:], (1.0, True))
        self.assertEqual(d["target"]["keys"], ["a", "b", "c"])
        self.assertTrue(d["divergence"]["beam_choice_is_best"])
        self.assertGreater(d["target"]["list_weight"], 0)
        # 设计方原文的绝对值口径（缺省）：活下来一方白得 0.6 × 30 = 18 分，刀口翻转权重被抬到 1.0
        self.assertEqual(R.score_option(d["options"][1]["result"], d), 120.0944)
        ab = {(p["better"], p["worse"]): p["weight"] for p in R.judge_decision(d)}
        self.assertEqual(ab[("b", "a")], 1.0)
        # v0 打分照旧可选
        self.assertEqual(len(R.judge_decision(d, score="v0")), 3)


class RefTest(unittest.TestCase):
    def test_load_ref_only_ok(self):
        with tempfile.TemporaryDirectory() as td:
            rows = [dict(dec([opt("x", res("dead")), opt("y", res("dead"))], point="p1"), order=0),
                    dict(dec([], point="p2"), order=1, status="failed")]
            with open(os.path.join(td, "decisions.raw.jsonl"), "w") as f:
                for r in rows:
                    f.write(json.dumps(r) + "\n")
            ref = R.load_ref(td)
            self.assertEqual(list(ref), [("Standard/IRONCLAD/S1", "p1")])
            self.assertEqual([o["key"] for o in ref[("Standard/IRONCLAD/S1", "p1")]["options"]], ["x", "y"])


class ScoreV11Test(unittest.TestCase):
    """设计方 v1.1 边界自检（回答第 2 节）。"""

    def test_bounded_res(self):
        self.assertEqual(R.bounded_res(30.0), 25.0)
        self.assertEqual(R.bounded_res(6.0), 6.0)
        self.assertEqual(R.bounded_res(-12.0), -3.0)
        self.assertEqual(R.bounded_res(-100.0), -4.0)
        self.assertEqual(R.bounded_res(-1.0), -0.25)

    def test_self_check_numbers(self):
        st = {"relics": [], "potions": [None, None], "gold": 200}
        death = lambda rem: dict(res("dead", end=17, start=5), death={"act": 1, "floor": 17, "room_type": "Boss"}, boss_rem_hp_frac=rem)
        self.assertAlmostEqual(R.terminal_score_v11(death(0.0), 5, None, st), 92.0)
        self.assertAlmostEqual(R.terminal_score_v11(death(0.05), 5, None, st), 91.15)
        self.assertAlmostEqual(R.terminal_score_v11(death(None), 5, None, st), 83.5)
        burn = res("passed_boss", hp=1, mhp=80, relics=0, gold=0)                       # 金币 200 → 0：Δres = −8 → B_res = −2
        self.assertAlmostEqual(R.terminal_score_v11(burn, 5, None, dict(st, gold=1000)), 98.0944, places=3)  # 封底 −4
        necro = res("passed_boss", hp=7, mhp=71, relics=0, gold=0)
        self.assertAlmostEqual(R.terminal_score_v11(necro, 5, None, dict(st, gold=1000)), 104.89, places=3)                # 设计方写 104.88（截断）
        self.assertAlmostEqual(R.pair_weight_v1(104.89 - 91.15, False), 0.3298, places=3)
        self.assertAlmostEqual(R.pair_weight_v1(98.0944 - 83.5, False), 0.3503, places=3)
        won1 = R.terminal_score_v11(res("won", hp=1, mhp=80, end=49), 40, None, st)
        self.assertAlmostEqual(won1, 109.6289, places=3)
        self.assertAlmostEqual(R.pair_weight_v1(won1 - 91.15, False), 0.4435, places=3)
        self.assertAlmostEqual(R.terminal_score_v11(res("won", hp=40, mhp=80, end=49), 40, None, st), 129.545, places=2)
        # 双活：半血、省 2 瓶药（+6）对烧 2 瓶药（−12 → −3）差 9
        self.assertAlmostEqual(R.bounded_res(6.0) - R.bounded_res(-12.0), 9.0)

    def test_no_inversion(self):
        st = {"relics": ["A"] * 8, "potions": ["P", "P", "P"], "gold": 999}
        worst_alive = R.terminal_score_v11(res("passed_boss", hp=1, mhp=200, relics=0, pot=0, gold=0), 5, None, st)
        best_dead = R.terminal_score_v11(dict(res("dead", end=17), death={"act": 1, "floor": 17, "room_type": "Boss"},
                                              boss_rem_hp_frac=0.0), 5, None, st)
        self.assertGreater(worst_alive, best_dead)
        self.assertGreaterEqual(worst_alive, 96.0)


class FuseTest(unittest.TestCase):
    def test_consistency_and_pearson(self):
        from laplace.search import rollout_fuse as F
        self.assertEqual(F.consistency(10, 8), (1.0, "both"))
        self.assertEqual(F.consistency(10, 3), (0.35, "one"))
        self.assertEqual(F.consistency(10, 0), (0.35, "one"))
        self.assertEqual(F.consistency(10, -3), (0.0, "weak_opposite"))
        self.assertEqual(F.consistency(10, -7), (None, "conflict"))
        self.assertEqual(F.pearson([1, 2], [5, 9]), 1.0)
        self.assertEqual(F.pearson([1, 2], [9, 5]), -1.0)
        self.assertEqual(F.pearson([1, 1, 1], [1, 2, 3]), 0.0)
        self.assertAlmostEqual(F.pearson([1, 2, 3], [2, 4, 6]), 1.0)

    def test_fuse_point(self):
        from laplace.search import rollout_fuse as F
        st = {"relics": ["R1", "R2", "R3"], "potions": [None, None], "gold": 0}
        dead = dict(res("dead", end=17), death={"act": 1, "floor": 17, "room_type": "Boss"})
        a40 = res("passed_boss", hp=40, mhp=80, relics=3)
        a10 = res("passed_boss", hp=10, mhp=80, relics=3)
        r1 = dict(dec([opt("a", a40, beam=True), opt("b", dead), opt("c", a10)]), state=st)
        r2 = dict(dec([opt("a", a40), opt("b", a10), opt("c", dead)], policy="GreedyElite"), state=st)
        rec, pairs, cnt = F.fuse_point(r1, r2, "v1.1", None, None)
        self.assertEqual(rec["keys"], ["a", "b", "c"])
        got = {(p["better"], p["worse"]): (p["consistency"], p["robust_flip_both"]) for p in pairs}
        self.assertEqual(got[("a", "b")][0], "both")                   # a 两边都明显好于 b
        self.assertTrue(got[("a", "b")][1] is False)                   # 第二策略里 b 活着：不是双策略稳健翻转
        self.assertEqual(cnt["conflict_dropped"], 1)                   # b、c 两策略显著反向
        self.assertAlmostEqual(sum(rec["soft"]), 1.0, places=5)
        self.assertGreater(rec["list_weight"], 0)


if __name__ == "__main__":
    unittest.main()
