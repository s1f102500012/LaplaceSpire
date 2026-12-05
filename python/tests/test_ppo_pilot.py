"""PPO 试点：塑形回报、半马尔可夫 GAE 与 PPO 损失的手算核对、掩码、价值头零初始化不改策略、领域词表扩展前后标准模式输出一致。

python -m unittest tests.test_ppo_pilot（回报 / GAE 只要 numpy；其余缺 torch 时跳过）。
"""
import copy
import unittest

try:
    import numpy as np

    HAVE_NP = True
except ImportError:
    HAVE_NP = False
try:
    import torch

    HAVE_TORCH = True
except ImportError:
    HAVE_TORCH = False


@unittest.skipUnless(HAVE_NP, "需要 numpy")
class RewardGaeTest(unittest.TestCase):
    def test_progress_return(self):
        from laplace.rl.ppo import progress_return

        self.assertAlmostEqual(progress_return(10, 1, False), 0.2)
        self.assertAlmostEqual(progress_return(18, 2, False), 0.36 + 0.1)
        self.assertAlmostEqual(progress_return(34, 3, False), 0.68 + 0.6)
        self.assertAlmostEqual(progress_return(49, 3, False), 0.98 + 2.1)
        self.assertAlmostEqual(progress_return(49, 3, True), 0.98 + 2.1 + 4.0)

    def test_step_rewards_semi_markov(self):
        from laplace.rl.ppo import progress_return, step_rewards

        prog = [(1, 1), (1, 1), (5, 1), (17, 1), (18, 2)]
        r = step_rewards(prog, (20, 2, False))
        self.assertEqual(len(r), 5)
        np.testing.assert_allclose(r, [0, 0.08, 0.24, 0.02 + 0.1, 0.04], atol=1e-12)
        self.assertAlmostEqual(r.sum(), progress_return(20, 2, False) - progress_return(1, 1, False))

    def test_gae_hand(self):
        from laplace.rl.ppo import gae

        r = np.array([0.1, 0.0, 1.0])
        v = np.array([0.5, 0.2, 0.3])
        lam = 0.95
        d = [0.1 + 0.2 - 0.5, 0.0 + 0.3 - 0.2, 1.0 + 0.0 - 0.3]          # γ = 1，局末之后价值 0
        a2 = d[2]
        a1 = d[1] + lam * a2
        a0 = d[0] + lam * a1
        adv, ret = gae(r, v, 1.0, lam)
        np.testing.assert_allclose(adv, [a0, a1, a2], atol=1e-12)
        np.testing.assert_allclose(ret, adv + v, atol=1e-12)
        # λ = 1：优势 = 蒙特卡洛回报 − 价值
        adv1, _ = gae(r, v, 1.0, 1.0)
        np.testing.assert_allclose(adv1, [1.1 - 0.5, 1.0 - 0.2, 1.0 - 0.3], atol=1e-12)


@unittest.skipUnless(HAVE_TORCH, "需要 numpy + torch")
class PpoLossTest(unittest.TestCase):
    def _inputs(self):
        logits = torch.tensor([[1.0, 0.0, -1e9], [0.5, 0.5, 2.0]])
        valid = torch.tensor([[True, True, False], [True, True, True]])
        logp = torch.log_softmax(logits, -1)
        chosen = torch.tensor([0, 2])
        return logits, valid, logp, chosen

    def test_hand_values(self):
        from laplace.rl.ppo import ppo_losses

        logits, valid, logp, chosen = self._inputs()
        lp = logp.gather(1, chosen[:, None]).squeeze(1)
        adv = torch.tensor([1.0, -2.0])
        ret = torch.tensor([0.5, 1.0])
        val = torch.tensor([0.0, 0.5])
        # 采样时的对数概率 = 当前（比值 1）：替代损失 = −mean(adv)，KL 0，裁剪比例 0
        L = ppo_losses(logp, valid, chosen, lp.detach(), adv, ret, val, 0.2)
        self.assertAlmostEqual(float(L["policy"]), 0.5, places=6)
        self.assertAlmostEqual(float(L["value"]), (0.25 + 0.25) / 2, places=6)
        self.assertAlmostEqual(float(L["approx_kl"]), 0.0, places=7)
        self.assertAlmostEqual(float(L["clipfrac"]), 0.0, places=7)
        p0 = torch.softmax(torch.tensor([1.0, 0.0]), -1)
        p1 = torch.softmax(torch.tensor([0.5, 0.5, 2.0]), -1)
        ent = (-(p0 * p0.log()).sum() - (p1 * p1.log()).sum()) / 2
        self.assertAlmostEqual(float(L["entropy"]), float(ent), places=5)
        # 比值偏离：第一步 r = e^{0.5}（优势正，裁到 1.2）、第二步 r = e^{-0.5}（优势负，min 取裁剪后的 0.8 × −2）
        old = lp.detach() - torch.tensor([0.5, -0.5])
        L2 = ppo_losses(logp, valid, chosen, old, adv, ret, val, 0.2)
        exp = -((min(np.exp(0.5), 1.2) * 1.0) + min(np.exp(-0.5) * -2.0, 0.8 * -2.0)) / 2
        self.assertAlmostEqual(float(L2["policy"]), exp, places=5)
        self.assertAlmostEqual(float(L2["clipfrac"]), 1.0, places=6)

    def test_mask_invariance(self):
        """非法槽位的 logits 怎么变都不影响损失与熵（概率与梯度严格为 0）。"""
        from laplace.rl.ppo import ppo_losses

        logits, valid, logp, chosen = self._inputs()
        lg = logits.clone().requires_grad_(True)
        L = ppo_losses(torch.log_softmax(lg.masked_fill(~valid, -1e9), -1), valid, chosen, torch.zeros(2), torch.ones(2),
                       torch.zeros(2), torch.zeros(2))
        (L["policy"] - 0.02 * L["entropy"]).backward()
        self.assertEqual(float(lg.grad[0, 2]), 0.0)
        lg2 = logits.clone()
        lg2[0, 2] = 123.0
        L2 = ppo_losses(torch.log_softmax(lg2.masked_fill(~valid, -1e9), -1), valid, chosen, torch.zeros(2), torch.ones(2),
                        torch.zeros(2), torch.zeros(2))
        for k in ("policy", "entropy", "approx_kl"):
            self.assertAlmostEqual(float(L[k]), float(L2[k]), places=6)


    def test_kl_estimators(self):
        """随机张量上：k3（approx_kl）与 k1（approx_kl_k1）的均值一致（都估 KL(old‖new)），k3 逐样本非负。"""
        from laplace.rl.ppo import ppo_losses

        g = torch.Generator().manual_seed(0)
        B, M = 20000, 5
        old_logits = torch.randn(B, M, generator=g)
        new_logits = old_logits + 0.1 * torch.randn(B, M, generator=g)
        valid = torch.ones(B, M, dtype=torch.bool)
        lo, ln = torch.log_softmax(old_logits, -1), torch.log_softmax(new_logits, -1)
        chosen = torch.multinomial(lo.exp(), 1, generator=g).squeeze(1)      # 按旧策略采样
        lp_old = lo.gather(1, chosen[:, None]).squeeze(1)
        z = torch.zeros(B)
        L = ppo_losses(ln, valid, chosen, lp_old, z, z, z)
        true_kl = float((lo.exp() * (lo - ln)).sum(-1).mean())
        self.assertGreater(float(L["approx_kl"]), 0.0)
        self.assertAlmostEqual(float(L["approx_kl"]), true_kl, delta=0.15 * true_kl)
        self.assertAlmostEqual(float(L["approx_kl_k1"]), true_kl, delta=0.5 * true_kl)
        lr = ln.gather(1, chosen[:, None]).squeeze(1) - lp_old
        self.assertGreaterEqual(float(((lr.exp() - 1) - lr).min()), -1e-6)   # float32 舍入

    def test_kl_window_stop(self):
        from laplace.rl.ppo import kl_window_stop

        t = 0.02
        self.assertFalse(kl_window_stop([0.5] * 9, t))                       # 不足 10 个不判
        self.assertFalse(kl_window_stop([0.005] * 30 + [0.2], t))            # 单个尖峰：最近 10 个均值 0.0245 < 0.03
        self.assertTrue(kl_window_stop([0.005] * 30 + [0.04] * 10, t))       # 持续偏大：均值 0.04 > 0.03
        self.assertFalse(kl_window_stop([0.5] * 20, 0.0))                    # target_kl = 0 不早停

def _dread_obs(base):
    o = copy.deepcopy(base)
    o["run"]["gameMode"] = "Dread"
    o["run"]["dominion"] = "VANTOM_DOMINION"
    for a, d in zip(o["omniscient"]["acts"], ("VANTOM_DOMINION", "KIN_DOMINION", "QUEEN_DOMINION")):
        a["dominion"] = d
    return o


@unittest.skipUnless(HAVE_TORCH, "需要 numpy + torch")
class InitInvarianceTest(unittest.TestCase):
    def setUp(self):
        from tests.test_macro_policy import _Env, _legal

        self.env = _Env(False)
        with torch.no_grad():
            for p in self.env.model.parameters():
                p.add_(0.05 * torch.randn_like(p))
        self.legal = _legal(3)

    def _logp(self, model, vocab, omni, obs_fn=None):
        from laplace.models.macro_features import CardTable, omni_slot_ids
        from laplace.train.train_macro_policy import batch_of, encode_record
        from tests.test_macro_policy import _obs

        o = _obs() if obs_fn is None else obs_fn(_obs())
        table = CardTable()
        rec = {"type": "step", "seed": "S1", "run_id": "r1", "observation": o, "legal_actions": self.legal, "chosen": 0, "won": True,
               "R": 1.0}
        it = encode_record(rec, self.env.cat, vocab, table, self.env.scat)
        with torch.no_grad():
            return model(batch_of([it], table.arrays(self.env.cat, vocab), omni_slot_ids(vocab, omni), "cpu")), it

    def test_value_head_zero_init_keeps_policy(self):
        m = copy.deepcopy(self.env.model)
        before, _ = self._logp(m, self.env.vocab, "boss")
        m.add_value_head()
        after, _ = self._logp(m, self.env.vocab, "boss")
        self.assertTrue(torch.equal(before["logp"], after["logp"]))
        self.assertEqual(float(after["value"].abs().max()), 0.0)

    def test_dominion_extension_standard_unchanged(self):
        from laplace.models.macro_policy import extend_dominion
        from laplace.rl.ppo_pilot import DOMINIONS

        m = copy.deepcopy(self.env.model)
        v = copy.deepcopy(self.env.vocab)
        before, _ = self._logp(m, v, "boss")
        new = extend_dominion(m, v, DOMINIONS)
        self.assertEqual(len(new), 12)
        self.assertEqual(m.enc.dominion.num_embeddings, v.size("dominion"))
        self.assertEqual(float(m.enc.dominion.weight[-12:].abs().max()), 0.0)
        after, _ = self._logp(m, v, "boss_dom")       # 标准模式：领域都为空，boss_dom 与 boss 同
        self.assertLess(float((before["logp"] - after["logp"]).abs().max()), 1e-6)
        # 恐惧模式观测：领域取到新行号，下一幕 / 最终幕领域进了 OMNI 槽位
        _, it = self._logp(m, v, "boss_dom", _dread_obs)
        self.assertEqual(int(it["state"]["g_cat"][3]), v.dominion("VANTOM_DOMINION"))
        self.assertGreater(v.dominion("VANTOM_DOMINION"), 1)
        slots = {v.tables["slot_type"][s] for s in it["state"]["o_slot"]}
        self.assertTrue({"dominion_next", "dominion_final"} <= slots)
        doms = {v.tables["dominion"][d] for d in it["state"]["o_dom"] if d}
        self.assertEqual(doms, {"KIN_DOMINION", "QUEEN_DOMINION"})


if __name__ == "__main__":
    unittest.main()


@unittest.skipUnless(HAVE_NP, "需要 numpy")
class SeedBaselineTest(unittest.TestCase):
    def test_offsets_center_first_step(self):
        from laplace.rl.ppo import gae, seed_baseline_offsets, step_rewards

        # 两颗种子：A 打 3 遍、B 打 2 遍、C 只 1 遍；各局的策略步进度与价值是手造的
        games = [("A", [(1, 1), (10, 1)], (17, 1, False), [0.3, 0.4]),
                 ("A", [(1, 1), (12, 1)], (20, 2, False), [0.3, 0.5]),
                 ("A", [(1, 1), (8, 1)], (9, 1, False), [0.2, 0.2]),
                 ("B", [(1, 1), (30, 2)], (49, 3, True), [1.0, 2.0]),
                 ("B", [(1, 1), (25, 2)], (34, 3, False), [0.9, 1.5]),
                 ("C", [(1, 1)], (5, 1, False), [0.1])]
        totals, v0, adv1 = [], [], []
        for s, prog, fin, v in games:
            r = step_rewards(prog, fin)
            totals.append(r.sum())
            v0.append(v[0])
            adv1.append(gae(r, np.array(v), 1.0, 1.0)[0])
        off = seed_baseline_offsets([g[0] for g in games], totals, v0)
        self.assertAlmostEqual(off[0], np.mean(totals[:3]) - np.mean(v0[:3]))
        self.assertEqual(off[0], off[2])
        self.assertEqual(off[5], 0.0)
        first = np.array([a[0] for a in adv1]) - off
        self.assertAlmostEqual(first[:3].sum(), 0.0, places=12)       # 同种子各遍第一步优势之和为 0（λ = 1）
        self.assertAlmostEqual(first[3:5].sum(), 0.0, places=12)
        self.assertAlmostEqual(first[5], adv1[5][0])                  # 单遍种子不动


@unittest.skipUnless(HAVE_TORCH, "需要 torch")
class LoadOptimLrTest(unittest.TestCase):
    def test_resume_uses_new_lr_and_keeps_moments(self):
        import os
        import tempfile

        from laplace.rl.ppo_pilot import load_optim

        torch.manual_seed(0)
        net = torch.nn.Linear(4, 3)
        opt = torch.optim.AdamW(net.parameters(), lr=1e-4, weight_decay=0.01)
        for _ in range(3):
            opt.zero_grad()
            net(torch.randn(8, 4)).pow(2).sum().backward()
            opt.step()
        sd = opt.state_dict()
        with tempfile.TemporaryDirectory() as d:
            p = os.path.join(d, "optim.pt")
            torch.save(sd, p)
            opt2 = torch.optim.AdamW(net.parameters(), lr=3e-5, weight_decay=0.0)
            old = load_optim(opt2, p, 3e-5, 0.0)
            self.assertIsNone(load_optim(opt2, os.path.join(d, "none.pt"), 1.0, 1.0))
        self.assertEqual(old, (1e-4, 0.01))
        for g in opt2.param_groups:
            self.assertEqual(g["lr"], 3e-5)
            self.assertEqual(g["weight_decay"], 0.0)
        st2 = opt2.state_dict()["state"]
        self.assertEqual(len(st2), len(net_params := list(net.parameters())))
        for i in range(len(net_params)):
            self.assertEqual(float(st2[i]["step"]), 3.0)
            for k in ("exp_avg", "exp_avg_sq"):
                self.assertTrue(torch.equal(st2[i][k], sd["state"][i][k]))
                self.assertGreater(float(st2[i][k].abs().sum()), 0.0)
