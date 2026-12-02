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

    def test_plan_rejects_holdout_prefix(self):
        from laplace.collect import plan
        from laplace.data import holdout

        raw = {"name": "t", "seed_prefix": "LHO", "shard_size": 2,
               "items": [{"task": "heuristic", "characters": ["DEFECT"], "policies": ["Balanced"], "mode": "Standard",
                          "ascension": 10, "runs": 2}]}
        with self.assertRaises(holdout.HoldoutError):
            plan.build(raw)
        raw["seed_prefix"] = "LKX"
        plan.build(raw)  # 普通前缀照常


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
        from laplace.models.macro_policy import save_policy
        from laplace.models.macro_policy_np import NpMacroPolicy, export

        for cross in (False, True):
            env = _Env(cross)
            with torch.no_grad():
                for p in env.model.parameters():
                    p.add_(0.05 * torch.randn_like(p))
            items = [env.sample(_legal(3)), env.sample(_legal(2))]
            with torch.no_grad():
                lp_t = env.model(env.batch(items))["logp"].numpy()
            with tempfile.TemporaryDirectory() as td:
                env.vocab.save(os.path.join(td, "policy_vocab.json"))
                save_policy(os.path.join(td, "policy.pt"), env.model, {"omni": "boss"})
                export(os.path.join(td, "policy.pt"), os.path.join(td, "pol"))
                npol = NpMacroPolicy(os.path.join(td, "pol"), env.raw)
                for it, row in zip(items, lp_t):
                    n = len(it["actions"])
                    legal = _legal(3) if n == 4 else _legal(2)
                    probs = npol.action_probs(_obs(), legal)
                    self.assertLess(float(np.abs(np.log(probs) - row[:n]).max()), 1e-5, cross)
                self.assertIsNone(npol.action_probs(_obs(), _legal(0)))
                self.assertIsNone(npol.action_probs(dict(_obs(), screenKind="rewards"), _legal(3)))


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
