"""局外动作策略头：留出集护栏、掩码与过滤、优势对称与零方差、训练端 / NumPy 推理端对数概率一致、单种子过拟合冒烟。

python -m unittest tests.test_macro_policy（护栏测试不需要 numpy / torch；其余缺 torch 时跳过）。
"""
import json
import os
import tempfile
import unittest
import warnings

try:
    import numpy as np
    import torch

    HAVE_TORCH = True
except ImportError:
    HAVE_TORCH = False

DATA = os.path.join(os.path.dirname(__file__), "data")
CATALOG = os.path.join(DATA, "oracle_catalog_subset.json")


class HoldoutTest(unittest.TestCase):
    def test_holdout_guard(self):
        from laplace.data import holdout

        self.assertTrue(holdout.is_holdout("LHO-DEFECT-001"))
        self.assertTrue(holdout.is_holdout(" lho-defect-200 "))
        self.assertFalse(holdout.is_holdout("LHA000123"))
        self.assertFalse(holdout.is_holdout("LKD-DEFECT-001"))
        self.assertEqual(len(holdout.HOLDOUT_SET), 200)
        self.assertTrue(all(holdout.is_holdout(s) for s in holdout.HOLDOUT_SET))
        with self.assertRaises(holdout.HoldoutError):
            holdout.check(["LKD-DEFECT-001", "LHO-DEFECT-017"], "测试")
        self.assertEqual(holdout.check(["LHO-DEFECT-017"], "评测", allow=True), ["LHO-DEFECT-017"])
        self.assertEqual(holdout.check(["LKD-DEFECT-001"], "测试"), [])
        self.assertTrue(holdout.mentions_holdout("DEFECT-LHO-DEFECT-001-Standard-A10-beam4-best"))

    def test_dev_guard(self):
        from laplace.data import holdout

        for s in ("LDV-DEFECT-001", " ldv-defect-100 ", "LDW-DEFECT-001", "ldw-defect-200"):
            self.assertTrue(holdout.is_dev(s), s)
        for s in ("LKQ-DEFECT-0001", "LHO-DEFECT-001", "LDX-DEFECT-001", None):
            self.assertFalse(holdout.is_dev(s), s)
        self.assertTrue(holdout.mentions_dev("DEFECT-LDW-DEFECT-017-Standard-A10-beam4-best"))
        self.assertTrue(holdout.mentions_dev("out/p3all/g0/Standard/DEFECT/LDV-DEFECT-003"))
        self.assertFalse(holdout.mentions_dev("out/p3all/g0/Standard/DEFECT/LKQ-DEFECT-0003"))
        holdout.check_dev(["LKQ-DEFECT-0001"], "测试")
        for bad in ("LDV-DEFECT-002", "LDW-DEFECT-150"):
            with self.assertRaises(holdout.HoldoutError):
                holdout.check_dev(["LKQ-DEFECT-0001", bad], "测试")

    def test_plan_rejects_holdout_prefix(self):
        from laplace.collect import plan
        from laplace.data import holdout

        raw = {"name": "t", "seed_prefix": "LHO", "shard_size": 2,
               "items": [{"task": "heuristic", "characters": ["DEFECT"], "policies": ["Balanced"], "mode": "Standard",
                          "ascension": 10, "runs": 2}]}
        with self.assertRaises(holdout.HoldoutError):
            plan.build(raw)
        raw["allow_holdout"] = True
        plan.build(raw)  # 评测计划显式放行
        raw.pop("allow_holdout")
        raw["seed_prefix"] = "LKX"
        plan.build(raw)  # 普通前缀照常

    def test_runner_and_policy_dataset_reject_holdout(self):
        from laplace.data import holdout
        from laplace.host_client.runner import check_runs_holdout

        with self.assertRaises(holdout.HoldoutError):
            check_runs_holdout([("DEFECT", "LHO-DEFECT-003", "Balanced")])
        self.assertEqual(check_runs_holdout([("DEFECT", "LHO-DEFECT-003", "Balanced")], allow=True), ["LHO-DEFECT-003"])
        self.assertEqual(check_runs_holdout([("DEFECT", "LKD-DEFECT-003", "Balanced")]), [])

    def test_policy_dataset_build_rejects_holdout(self):
        from laplace.data import holdout, policy_dataset

        with tempfile.TemporaryDirectory() as td:
            d = os.path.join(td, "b", "Standard", "DEFECT", "LHO-DEFECT-007")
            os.makedirs(d)
            with open(os.path.join(d, "summary.json"), "w") as f:
                json.dump({"seed": "LHO-DEFECT-007", "character": "DEFECT", "won": False}, f)
            with open(os.path.join(d, "best_trajectory.macro.jsonl"), "w") as f:
                f.write(json.dumps({"kind": "start", "seed": "LHO-DEFECT-007"}) + "\n")
                f.write(json.dumps({"kind": "end", "won": False}) + "\n")
            with self.assertRaises(holdout.HoldoutError):
                policy_dataset.build([os.path.join(td, "b")], os.path.join(td, "out"))
            policy_dataset.build([os.path.join(td, "b")], os.path.join(td, "out"), allow_holdout=True)


def _obs():
    from tests.test_macro_oracle import make_obs

    o = make_obs(floor=4, screen="card_reward")
    o["screen"] = {"kind": "card_reward", "cards": [{"id": c, "upgrades": 0} for c in ("BASH", "MOLTEN_FIST", "DRUM_OF_BATTLE")]}
    return o


def _legal(n=3):
    acts = [{"index": i, "card": c, "upgrades": 0, "key": f"card_reward:pick:{i}:{c}", "kind": "card_reward_pick"}
            for i, c in enumerate(("BASH", "MOLTEN_FIST", "DRUM_OF_BATTLE")[:n])]
    return acts + [{"option": "Skip", "key": "card_reward:alt:Skip", "kind": "card_reward_alt"}]


class _Env:
    def __init__(self, cross=False):
        from laplace.data.catalog import Catalog
        from laplace.models.macro_features import CardTable, build_macro_vocab, omni_slot_ids
        from laplace.models.macro_oracle import MacroConfig
        from laplace.models.macro_policy import build_policy
        from laplace.models.policy_features import build_policy_vocab
        from laplace.search.scoring import Cat

        warnings.simplefilter("ignore")
        with open(CATALOG) as f:
            self.raw = json.load(f)
        self.cat = Catalog(self.raw)
        self.scat = Cat(self.raw)
        base = build_macro_vocab(self.cat, sources=["beam"])
        self.vocab = build_policy_vocab(base, self.cat)
        self.table = CardTable()
        torch.manual_seed(0)
        ocfg = MacroConfig.from_vocab(base, d_model=32, n_layers=1, n_heads=4, d_ff=64, dropout=0.0)
        self.model = build_policy(ocfg, self.vocab, cross_attn=cross).eval()
        self.omni = omni_slot_ids(self.vocab, "boss")

    def sample(self, legal, chosen=0, **kw):
        from laplace.train.train_macro_policy import encode_record

        rec = dict({"type": "step", "seed": "S1", "run_id": "r1", "observation": _obs(), "legal_actions": legal, "chosen": chosen,
                    "won": True, "R": 1.0}, **kw)
        return encode_record(rec, self.cat, self.vocab, self.table, self.scat)

    def batch(self, items):
        from laplace.train.train_macro_policy import batch_of

        return batch_of(items, self.table.arrays(self.cat, self.vocab), self.omni, "cpu")


@unittest.skipUnless(HAVE_TORCH, "需要 numpy + torch")
class MaskAndFilterTest(unittest.TestCase):
    def test_padding_prob_and_grad_zero(self):
        env = _Env()
        items = [env.sample(_legal(1)), env.sample(_legal(3))]  # 2 个候选 vs 4 个候选
        b = env.batch(items)
        env.model.train()
        h, valid, z = env.model.enc.encode(b)
        out = env.model(b)
        self.assertEqual(float(out["logp"][0, 2:].exp().sum()), 0.0)  # 补齐槽位概率严格为 0
        logits = out["logits"]
        logits.retain_grad()
        loss = -out["logp"][0, 0] - out["logp"][1, 1]
        loss.backward()
        self.assertEqual(float(logits.grad[0, 2:].abs().sum()), 0.0)  # 补齐槽位梯度严格为 0
        self.assertGreater(float(logits.grad[0, :2].abs().sum()), 0.0)

    def test_filtered_steps(self):
        from laplace.models.policy_features import is_policy_step
        from laplace.train.train_macro_policy import step_losses

        env = _Env()
        o = _obs()
        self.assertFalse(is_policy_step(o, _legal(0)))  # 只剩跳过：单选
        o2 = dict(o, screenKind="rewards")
        self.assertFalse(is_policy_step(o2, _legal(3)))
        o3 = dict(o, screenKind="card_select", screen={"kind": "card_select", "inCombat": True})
        self.assertFalse(is_policy_step(o3, _legal(3)))
        self.assertIsNone(env.sample(_legal(0)))  # 编码时直接丢掉
        a, b = env.sample(_legal(3), chosen=1), env.sample(_legal(3), chosen=2)
        for s in (a, b):
            s["bc_w"], s["awr_w"] = 1.0, 0.5
        b["use"] = 0.0  # 被过滤的步
        out = env.model(env.batch([a, b]))
        lb, la, ws = step_losses(out, [a, b], "cpu")
        out1 = env.model(env.batch([a]))
        lb1, la1, ws1 = step_losses(out1, [a], "cpu")
        self.assertAlmostEqual(float(lb), float(lb1), places=6)
        self.assertAlmostEqual(float(la), float(la1), places=6)
        self.assertEqual(float(ws), float(ws1))


@unittest.skipUnless(HAVE_TORCH, "需要 numpy + torch")
class AdvantageTest(unittest.TestCase):
    def test_symmetry_and_zero_variance(self):
        from laplace.train.train_macro_policy import group_advantage

        self.assertEqual(group_advantage({"a": 0.3, "b": 0.3, "c": 0.3}), {})  # 全同组：整组跳过，不出 NaN
        self.assertEqual(group_advantage({"a": 1.0}), {})
        A = group_advantage({"a": 1.02, "b": 0.31})
        B = group_advantage({"a": 0.31, "b": 1.02})
        self.assertAlmostEqual(A["a"], -B["a"])
        self.assertAlmostEqual(A["b"], -B["b"])
        self.assertGreater(A["a"], 0)
        for v in group_advantage({"a": 1.0, "b": 0.0, "c": 0.0, "d": 0.0, "e": 0.0}).values():
            self.assertTrue(-3.0 <= v <= 3.0 and v == v)

    def test_assign_weights(self):
        from laplace.train.train_macro_policy import assign_weights

        def st(run, won, R, key, sig="s", div=False, src="beam"):
            return {"seed_key": "Standard:S", "run_id": run, "won": won, "R": R, "chosen_key": key, "sig": sig, "div": div,
                    "source": src, "use": 1.0, "w": 1.0}
        steps = [st("w1", True, 1.0, "k1", div=True), st("w2", True, 1.0, "k1", div=True), st("l1", False, 0.3, "k2"),
                 st("g", True, 1.0, "k3", src="greedy:Balanced")]
        assign_weights(steps)
        self.assertAlmostEqual(steps[0]["bc_w"], 2.5 / 2)  # 分歧加权 2.5，同 (签名, 动作) 两份合并
        self.assertEqual(steps[2]["bc_w"], 0.0)
        self.assertEqual(steps[3]["bc_w"], 0.0)  # 贪心缺省不进模仿
        self.assertGreater(steps[0]["awr_w"], 0.0)
        self.assertEqual(steps[2]["awr_w"], 0.0)


@unittest.skipUnless(HAVE_TORCH, "需要 numpy + torch")
class TrainInferParityTest(unittest.TestCase):
    def test_logp_parity(self):
        from laplace.data.policy_dataset import decision_view
        from laplace.models.macro_policy import save_policy
        from laplace.models.policy_np import export, load_policy

        tel = [0.1, 1.0, 0.3, 1.0, 0.2, 0.1, 0.5, 0.4]
        for cross in (False, True):
            env = _Env(cross)
            with torch.no_grad():
                for p in env.model.parameters():
                    p.add_(0.05 * torch.randn_like(p))
            items = [env.sample(_legal(3), x_tel=tel), env.sample(_legal(2), x_tel=tel)]
            with torch.no_grad():
                lp_t = env.model(env.batch(items))["logp"].numpy()
            with tempfile.TemporaryDirectory() as td:
                env.vocab.save(os.path.join(td, "policy_vocab.json"))
                save_policy(os.path.join(td, "policy.pt"), env.model, {"omni": "boss"})
                export(os.path.join(td, "policy.pt"), os.path.join(td, "pol"))
                scorer = load_policy(os.path.join(td, "pol"), catalog=env.raw)
                for it, row, legal in zip(items, lp_t, (_legal(3), _legal(2))):
                    o = _obs()
                    (keys, fields, _), _ = decision_view("card_reward", o["screen"], legal)
                    probs = scorer(o, "card_reward", keys, fields, tel=tel)
                    self.assertAlmostEqual(sum(probs), 1.0, places=9)
                    self.assertLess(float(np.abs(np.log(probs) - row[:len(keys)]).max()), 1e-5, cross)
                self.assertIsNone(scorer(_obs(), "rewards", ["a", "b"], [{}, {}]))
                self.assertIsNone(scorer(_obs(), "card_reward", ["a"], [{}]))


@unittest.skipUnless(HAVE_TORCH, "需要 numpy + torch")
class TelemetryOnlineOfflineTest(unittest.TestCase):
    def test_neural_policy_accumulates_like_training(self):
        """采样端 NeuralPolicy 每场战斗 observe_combat 一次累计的遥测，与训练端（macro_dataset.telemetry 读战斗日志）逐步相等。"""
        from laplace.data.macro_dataset import read_combats, telemetry
        from laplace.policies.neural import NeuralPolicy

        with open(os.path.join(DATA, "beam_tel_sample.json")) as f:
            d = json.load(f)
        with open(CATALOG) as f:
            raw = json.load(f)
        pol = NeuralPolicy("Neural:stub-uniform@tau=1#s=0", raw, seed="X")
        with tempfile.TemporaryDirectory() as td:
            p = os.path.join(td, "x.combat.jsonl")
            with open(p, "w") as f:
                for c in d["combats"]:
                    f.write(json.dumps(c) + "\n")
            offline = read_combats(p)
        pending = sorted(d["combats"], key=lambda c: c["macro_step"])
        n = 0
        for s in d["steps"]:
            while pending and pending[0]["macro_step"] < s["step"]:
                pol.observe_combat(pending.pop(0))   # runner 在战斗步调用；之后的决策步都能看到
            online = np.array(pol.telemetry({"run": {"act": s["act"]}}), np.float32)
            self.assertTrue(np.array_equal(online, telemetry(offline, s["step"], s["act"])), s)
            n += 1
        self.assertGreater(n, 200)


@unittest.skipUnless(HAVE_TORCH, "需要 numpy + torch")
class OverfitSmokeTest(unittest.TestCase):
    def test_one_seed_win_loss(self):
        from laplace.train.train_macro_policy import assign_weights, train

        env = _Env()
        win = env.sample(_legal(3), chosen=2, run_id="win", won=True, R=1.03, div=True)
        lose = env.sample(_legal(3), chosen=1, run_id="lose", won=False, R=0.31, div=True)
        pair = dict(win, type="pair", pos=2, neg=1, w=1.0)
        steps = [win, lose]
        assign_weights(steps)
        ctab = env.table.arrays(env.cat, env.vocab)
        train(env.model, steps, [pair], [], [], ctab, env.omni, "cpu", epochs=40, bs=8, lr=3e-3, patience=100, log_fn=lambda *a: None)
        with torch.no_grad():
            p = env.model(env.batch([win]))["logp"][0].exp()
        self.assertGreater(float(p[2]), 0.95)
        self.assertGreater(float(p[2]), float(p[1]))


if __name__ == "__main__":
    unittest.main()


@unittest.skipUnless(HAVE_TORCH, "需要 numpy + torch")
class ShopLeaveTest(unittest.TestCase):
    def _shop_obs(self, gold=250, floor=20):
        from tests.test_macro_oracle import make_obs

        o = make_obs(floor=floor, screen="shop")
        o["player"]["gold"] = gold
        o["screen"] = {"kind": "shop", "shop": [
            {"entry": 0, "cost": 150, "stocked": True, "kind": "relic", "relic": {"id": "ANCHOR"}},
            {"entry": 1, "cost": 300, "stocked": True, "kind": "relic", "relic": {"id": "AKABEKO"}},
            {"entry": 2, "cost": 75, "stocked": True, "kind": "card_removal"},
            {"entry": 3, "cost": 60, "stocked": False, "kind": "relic", "relic": {"id": "X"}}]}
        return o

    def test_opportunity_features(self):
        from laplace.models.policy_features import action_features, shop_opportunity

        env = _Env()
        o = self._shop_obs()
        op = shop_opportunity(o, env.scat)
        self.assertEqual((op["relics"], op["removal"], op["any"]), (1, True, True))  # 300 买不起、下架的不算
        self.assertAlmostEqual(op["floors_left"], 28 / 48)
        f = action_features({"kind": "shop_leave"}, o, env.cat, env.vocab, env.table, env.scat)
        self.assertEqual(f["a_cont"].shape, (16,))
        self.assertAlmostEqual(float(f["a_cont"][12]), 0.5)
        self.assertEqual(float(f["a_cont"][14]), 1.0)
        self.assertAlmostEqual(float(f["a_cont"][15]), 28 / 48, places=6)
        g = action_features({"kind": "shop_buy", "entryKind": "relic", "item": "ANCHOR", "cost": 150}, o, env.cat, env.vocab,
                            env.table, env.scat)
        self.assertTrue(np.all(g["a_cont"][12:] == 0))  # 只给离店动作
        poor = shop_opportunity(self._shop_obs(gold=10), env.scat)
        self.assertFalse(poor["any"])

    def test_bad_leave_mask(self):
        from laplace.train.train_macro_policy import assign_weights

        def st(run, bad):
            return {"seed_key": "Standard:S", "run_id": run, "won": True, "R": 1.0, "chosen_key": "shop:leave", "sig": run,
                    "div": False, "source": "beam", "use": 1.0, "w": 1.0, "bad_leave": bad}
        steps = [st("a", True), st("b", False)]
        assign_weights(steps)
        self.assertEqual(steps[0]["bc_w"], 0.0)
        self.assertEqual(steps[1]["bc_w"], 1.0)
        steps = [st("a", True)]
        assign_weights(steps, bad_leave="down", bad_leave_weight=0.25)
        self.assertEqual(steps[0]["bc_w"], 0.25)
        steps = [st("a", True)]
        assign_weights(steps, bad_leave="keep")
        self.assertEqual(steps[0]["bc_w"], 1.0)

    def test_val_score_excludes_shop(self):
        from laplace.train.train_macro_policy import val_score

        ev = {"_all": {"pair_acc": 0.6}, "card_reward": {"mean_logp": -0.8}, "map": {"mean_logp": -0.6},
              "event": {"mean_logp": -0.7}, "rest_site": {"mean_logp": -0.5}, "shop": {"mean_logp": -9.0}}
        self.assertAlmostEqual(val_score(ev), 0.6 - 0.65)
