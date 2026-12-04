"""PPO 学习端提速的等价性（rl/ppo_fast.py）：
- 整轮预补齐 StepStore.batch(ix) 与逐批 batch_of 逐位相同（键、dtype、形状、数值）；
- ppo_update 预补齐（缺省）与 --no-prebatch 在固定随机种子下逐位相同（参数、优化器状态、各统计量；带 dropout，随机数消耗也一致）；
- 多进程编码 encode_games(procs=2) 与单进程逐位相同（items / games / 牌键表）；
- 数据并行 --update-procs 2（dropout 关掉时）与单进程数学上同一个梯度：参数与统计量在浮点误差内一致。
小模型、v3 检查点（五组旁路全开、各支路给非零值）、三类界面 × 三幕 × 不同牌组长度的合成策略步。
PpoUpdateSpeedV4Test：v4 检查点（v4 六组全开、给非零值），一部分步带外壳预看（选路 / 战后奖励 / 事件 / 选牌）：
StepStore 带齐 v4 的全部新键且与 batch_of 逐位相同、多进程编码（选牌预看的结果牌行号也要重映射）与预补齐更新逐位相同。
python -m unittest tests.test_ppo_update_speed
"""
import argparse
import copy
import gzip
import json
import os
import shutil
import tempfile
import unittest
import warnings

try:
    import numpy as np
    import torch

    HAVE_TORCH = True
except ImportError:
    HAVE_TORCH = False

OMNI_V3 = "boss_dom_elite_omni"
AFFL = "FREEZING"          # 苦难表在 r029 样本里是空的：任何苦难都记 UNK（行号 1，非零）


def _same(x, y, path="") -> list:
    """逐位比较两份编码结果（dict / list / ndarray / 标量，类型也要一致）；返回不同之处。"""
    if type(x) is not type(y):
        return [f"{path}: 类型 {type(x).__name__} vs {type(y).__name__}"]
    if isinstance(x, np.ndarray):
        return [] if (x.dtype == y.dtype and x.shape == y.shape and np.array_equal(x, y)) else [f"{path}: 数组不同"]
    if isinstance(x, dict):
        if list(x) != list(y):
            return [f"{path}: 键不同"]
        return [d for k in x for d in _same(x[k], y[k], f"{path}.{k}")]
    if isinstance(x, (list, tuple)):
        if len(x) != len(y):
            return [f"{path}: 长度不同"]
        return [d for i, (a, b) in enumerate(zip(x, y)) for d in _same(a, b, f"{path}[{i}]")]
    return [] if x == y else [f"{path}: {x!r} vs {y!r}"]


@unittest.skipUnless(HAVE_TORCH, "需要 numpy + torch")
class PpoUpdateSpeedTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        from laplace.data.policy_dataset import decision_view
        from laplace.models.macro_features import CardTable, omni_slot_ids
        from laplace.models.macro_policy import extend_dominion
        from laplace.rl.ppo import step_rewards
        from laplace.rl.ppo_pilot import DOMINIONS, load_ckpt, save_ckpt, upgrade_ckpt
        from tests.test_macro_oracle import make_obs
        from tests.test_macro_policy import _Env, _legal, _obs
        from tests.test_policy_inputs2 import _event_legal, _event_obs, _map_legal, _map_obs
        from tests.test_policy_inputs3 import _with_act
        from tests.test_ppo_pilot import _dread_obs

        warnings.simplefilter("ignore")
        cls.env = env = _Env(False)
        extend_dominion(env.model, env.vocab, DOMINIONS)
        env.model.add_value_head()
        cls.td = tempfile.mkdtemp()
        v1, v3 = os.path.join(cls.td, "v1"), os.path.join(cls.td, "v3")
        save_ckpt(v1, env.model, env.vocab, {}, {"omni": "boss_dom"})
        upgrade_ckpt(v1, v3, OMNI_V3)
        cls.ckd = v3
        m, cls.vocab, _, _ = load_ckpt(v3)
        torch.manual_seed(5)
        with torch.no_grad():
            for p in m.parameters():                     # 零初始化的支路也给非零值（模拟训练过）
                p.add_(0.05 * torch.randn_like(p))
        cls.state0 = copy.deepcopy(m.state_dict())
        cls.raw = env.raw
        # 合成对局：每局若干策略步（三类界面 × 不同牌组长度），幕号随局变
        rng = np.random.default_rng(0)
        cls.games_raw = []
        for gi in range(6):
            act = 1 + gi % 3
            steps = []
            for k in range(3 + gi % 3):
                n_extra = int(rng.integers(0, 25))
                base = make_obs(floor=4 + k, n_extra=n_extra)
                o_card = _obs()
                o_card["player"]["deck"] = base["player"]["deck"]
                for o_ in (o_card, base):                   # 牌组顺序每步打乱：各块登记牌键的先后不同，合并时要真的重映射
                    o_["player"]["deck"] = [o_["player"]["deck"][j] for j in rng.permutation(len(o_["player"]["deck"]))]
                f = lambda o: _with_act(_dread_obs(o), act, gi % 2 == 0)
                case = [(f(o_card), "card_reward", _legal(1 + k % 3)), (f(_event_obs(base)), "event", _event_legal()),
                        (f(_map_obs(base)), "map", _map_legal())][(gi + k) % 3]
                obs, screen, legal = case
                (keys, fields, _), _ = decision_view(screen, obs.get("screen") or {}, legal)
                for j, fd in enumerate(fields):                 # 一部分候选牌带附魔 / 苦难（v3 的 a_cmench / a_cmaffl 非零）
                    if fd.get("cat") == "card_reward_pick" and (j + k + gi) % 2 == 0:
                        fd["ench"] = "SHARPx2"
                        fd["affl"] = AFFL + "x1"
                steps.append({"obs": obs, "fields": fields, "tel": [0.1 * k] * 8, "chosen": int(rng.integers(0, len(fields))),
                              "logp": float(-rng.random()), "prog": [4 + k, act], "screen": screen})
            cls.games_raw.append({"seed": f"DRT-DEFECT-000-{gi:05d}", "max_floor": 8 + gi, "max_act": act, "won": False,
                                  "steps_rec": steps})
        cls.gdir = os.path.join(cls.td, "games")
        os.makedirs(cls.gdir)
        cls.paths = []
        for g in cls.games_raw:
            p = os.path.join(cls.gdir, g["seed"] + ".json.gz")
            with gzip.open(p, "wt") as fh:
                json.dump(g, fh)
            cls.paths.append(p)

    @classmethod
    def tearDownClass(cls):
        shutil.rmtree(cls.td, ignore_errors=True)

    def _encode(self, procs=1):
        from laplace.data.catalog import Catalog
        from laplace.rl.ppo_pilot import encode_games

        return encode_games(self.paths, self.vocab, Catalog(self.raw), self.raw, {}, 3, procs=procs)

    def _model(self, dropout):
        from laplace.rl.ppo_pilot import load_ckpt

        m, _, _, _ = load_ckpt(self.ckd)
        m.load_state_dict(self.state0)
        for blk in m.enc.blocks:
            blk.drop.p = dropout
        opt = torch.optim.AdamW([p for p in m.parameters() if p.requires_grad], lr=1e-2)
        return m, opt

    def _args(self, **kw):
        return argparse.Namespace(**dict(dict(lam=0.95, seed=7, epochs=2, minibatch=8, norm_adv=True, clip=0.2, vf_coef=0.5, ent_coef=0.02,
                                              target_kl=0.0, max_grad_norm=1.0, seed_baseline=False), **kw))

    def _update(self, dropout, **kw):
        from laplace.data.catalog import Catalog
        from laplace.models.macro_features import omni_slot_ids
        from laplace.rl.ppo_pilot import ppo_update

        items, games, table = self._encode()
        m, opt = self._model(dropout)
        torch.manual_seed(11)
        st = ppo_update(m, opt, items, games, table.arrays(Catalog(self.raw), self.vocab), omni_slot_ids(self.vocab, OMNI_V3),
                        self._args(**kw))
        return m, opt, st

    def test_store_batch_bitwise(self):
        from laplace.data.catalog import Catalog
        from laplace.models.macro_features import omni_slot_ids
        from laplace.rl.ppo_fast import StepStore
        from laplace.train.train_macro_policy import batch_of

        items, _, table = self._encode()
        self.assertGreater(len(items), 15)
        ctab = table.arrays(Catalog(self.raw), self.vocab)
        rng = np.random.default_rng(1)
        for omni in (omni_slot_ids(self.vocab, OMNI_V3), omni_slot_ids(self.vocab, "boss"), set()):
            store = StepStore.build(items, ctab, omni)
            if omni == omni_slot_ids(self.vocab, OMNI_V3):   # v3 新增的键都在、且确实有非零值
                full = store.batch(np.arange(len(items)))
                for k in ("x_elite", "x_ahead", "x_normal", "x_relic", "x_evq", "x_ancient", "a_cmench", "a_cmaffl",
                          "a_xent", "a_optkey", "a_cont2"):
                    self.assertIn(k, full)
                    self.assertTrue(bool(full[k].ne(0).any()), k)
            for n in (1, 3, 8, len(items)):
                ix = rng.permutation(len(items))[:n]
                ref = batch_of([items[i] for i in ix], ctab, omni, "cpu")
                got = store.batch(ix)
                self.assertEqual(sorted(ref), sorted(got))
                for k in ref:
                    self.assertEqual(ref[k].dtype, got[k].dtype, k)
                    self.assertTrue(torch.equal(ref[k], got[k]), (k, n))

    def test_prebatch_update_bitwise(self):
        m0, o0, s0 = self._update(0.1, prebatch=False)
        m1, o1, s1 = self._update(0.1)
        for k, v in m0.state_dict().items():
            self.assertTrue(torch.equal(v, m1.state_dict()[k]), k)
        so, s1o = o0.state_dict()["state"], o1.state_dict()["state"]
        for i in so:
            for kk in so[i]:
                self.assertTrue(torch.equal(torch.as_tensor(so[i][kk]), torch.as_tensor(s1o[i][kk])))
        self.assertEqual(s0, s1)
        self.assertEqual(s0["minibatches"], 2 * ((s0["n_steps"] + 7) // 8))
        # 参数确实动了（不是两边都没更新）
        self.assertFalse(all(torch.equal(v, self.state0[k]) for k, v in m1.state_dict().items()))

    def test_encode_procs_bitwise(self):
        i1, g1, t1 = self._encode(1)
        i2, g2, t2 = self._encode(2)
        self.assertEqual(_same((i1, g1, t1.keys), (i2, g2, t2.keys)), [])
        # 分块后各块各自登记的牌键行号确实与全局不同（合并时真的做了重映射）
        from laplace.rl.ppo_fast import encode_chunk
        from laplace.models.macro_features import CardTable
        from laplace.data.catalog import Catalog
        from laplace.search.scoring import Cat

        tb = CardTable()
        encode_chunk(3, self.paths[3:], self.vocab, Catalog(self.raw), Cat(self.raw), Cat(self.raw), 3, tb)
        self.assertNotEqual(tb.keys[1:], t1.keys[1:len(tb.keys)])

    def test_data_parallel_close(self):
        """dropout 关掉时，同一个小批的梯度：数据并行（2 份）与单进程在浮点误差内相同；整轮更新也贴近
        （Adam 会放大接近 0 的梯度上的舍入差，所以整轮只要求宽松一致）。"""
        from laplace.data.catalog import Catalog
        from laplace.models.macro_features import omni_slot_ids
        from laplace.rl.ppo import ppo_losses
        from laplace.rl.ppo_fast import DataParallel, StepStore

        items, games, table = self._encode()
        store = StepStore.build(items, table.arrays(Catalog(self.raw), self.vocab), omni_slot_ids(self.vocab, OMNI_V3))
        ix = np.random.default_rng(2).permutation(len(items))[:11]
        rng = np.random.default_rng(3)
        ad = torch.tensor(rng.normal(size=len(ix)), dtype=torch.float32)
        lp_old, ret = -rng.random(len(ix)), rng.normal(size=len(ix))
        m, _ = self._model(0.0)
        m.train()
        b = store.batch(ix)
        o = m(b)
        L = ppo_losses(o["logp"], b["a_valid"], torch.from_numpy(store.a["chosen"][ix]), torch.tensor(lp_old, dtype=torch.float32), ad,
                       torch.tensor(ret, dtype=torch.float32), o["value"], 0.2)
        (L["policy"] + 0.5 * L["value"] - 0.02 * L["entropy"]).backward()
        g_ref = {n: p.grad.clone() for n, p in m.named_parameters() if p.grad is not None}
        m2, _ = self._model(0.0)
        dp = DataParallel(m2, store, 2, 2, 7)
        try:
            S = dp.step_grads(ix, ad, lp_old, ret, 0.2, 0.5, 0.02)
        finally:
            dp.close(torch.get_num_threads())
        g_dp = {n: p.grad for n, p in m2.named_parameters() if p.grad is not None}
        self.assertEqual(sorted(g_ref), sorted(g_dp))          # 参与计算的参数集合相同（没参与的保持 None）
        for n, g in g_ref.items():
            self.assertTrue(torch.allclose(g, g_dp[n], rtol=1e-4, atol=1e-6), n)
        for k in ("policy", "value", "entropy", "approx_kl", "clipfrac"):
            self.assertAlmostEqual(float(L[k]), S[k] / len(ix), places=5, msg=k)
        m0, _, s0 = self._update(0.0)
        m1, _, s1 = self._update(0.0, update_procs=2)
        self.assertEqual(s0["minibatches"], s1["minibatches"])
        for k in ("lp_parity_max_abs", "explained_var"):          # 第一次前向（各块边界相同）
            self.assertAlmostEqual(s0[k], s1[k], places=5, msg=k)
        for k in ("policy", "value", "entropy"):
            self.assertAlmostEqual(s0[k], s1[k], places=2, msg=k)


OMNI_V4 = "boss_dom_elite_omni4"
# v4 新增的批量键（状态侧两个总在；候选侧有一个候选带 a_pkent 就整批都带，a_slc* 由 a_slctok 查牌键表）
V4_KEYS = ("x_ancopt", "x_deck", "a_pkroom", "a_pkevt", "a_pkent", "a_pkcont", "a_rwent", "a_rwcont", "a_eoent", "a_eocont",
           "a_slctok", "a_slench", "a_slent", "a_slcont", "a_slcid", "a_slctype", "a_slcrar", "a_slccont")


@unittest.skipUnless(HAVE_TORCH, "需要 numpy + torch")
class PpoUpdateSpeedV4Test(unittest.TestCase):
    """v4 检查点（v3 五组 + v4 六组全开、全部支路给非零值）、一部分步带外壳预看（选路 / 战后奖励 / 事件 / 选牌），
    另有不带预看的选牌奖励步与旧事件步：StepStore 与 batch_of 逐位相同、多进程编码逐位相同、预补齐更新逐位相同。"""

    @classmethod
    def setUpClass(cls):
        from laplace.data.policy_dataset import decision_view
        from laplace.models.macro_policy import extend_dominion
        from laplace.models.peek_features import compact_event, compact_nodes, compact_select
        from laplace.rl.ppo_pilot import DOMINIONS, load_ckpt, save_ckpt, upgrade_ckpt
        from tests.test_macro_oracle import make_obs
        from tests.test_macro_policy import _Env, _legal, _obs
        from tests.test_policy_inputs2 import _event_legal, _event_obs
        from tests.test_policy_inputs3 import _with_act
        from tests.test_policy_inputs4 import (_event_result, _map_legal3, _map_obs3, _nodes_result, _select_legal, _select_obs,
                                               _select_result, _with_ancient_opts)
        from tests.test_ppo_pilot import _dread_obs

        warnings.simplefilter("ignore")
        env = _Env(False)
        extend_dominion(env.model, env.vocab, DOMINIONS)
        env.model.add_value_head()
        cls.td = tempfile.mkdtemp()
        v1, v3, v4 = (os.path.join(cls.td, x) for x in ("v1", "v3", "v4"))
        save_ckpt(v1, env.model, env.vocab, {}, {"omni": "boss_dom"})
        upgrade_ckpt(v1, v3, OMNI_V3)
        upgrade_ckpt(v3, v4, OMNI_V4)
        cls.ckd = v4
        m, cls.vocab, _, ex = load_ckpt(v4)
        assert int(ex["feat_ver"]) == 4
        torch.manual_seed(6)
        with torch.no_grad():
            for p in m.parameters():                     # 零初始化的 v3 / v4 支路也给非零值，新键才真的影响输出
                p.add_(0.05 * torch.randn_like(p))
        cls.state0 = copy.deepcopy(m.state_dict())
        cls.raw = env.raw
        pn, pe = compact_nodes(_nodes_result()), compact_event(_event_result())
        rng = np.random.default_rng(0)
        cls.games_raw = []
        for gi in range(6):
            act = 1 + gi % 3
            steps = []
            for k in range(4 + gi % 2):
                base = make_obs(floor=4 + k, n_extra=int(rng.integers(0, 25)))
                base["player"]["deck"] = [base["player"]["deck"][j] for j in rng.permutation(len(base["player"]["deck"]))]
                o_card = _obs()
                o_card["player"]["deck"] = base["player"]["deck"]
                f = lambda o: _with_ancient_opts(_with_act(_dread_obs(o), act, gi % 2 == 0))
                so = f(_select_obs(base))
                case = [(f(o_card), "card_reward", _legal(1 + k % 3), None),
                        (f(_event_obs(base)), "event", _event_legal(), pe),
                        (f(_map_obs3(base)), "map", _map_legal3(), pn),
                        (so, "card_select", _select_legal(), compact_select(_select_result(), so["screen"])),
                        (f(_event_obs(base)), "event", _event_legal(), None)][(gi + k) % 5]
                obs, screen, legal, pk = case
                (keys, fields, _), _ = decision_view(screen, obs.get("screen") or {}, legal)
                st = {"obs": obs, "fields": fields, "tel": [0.1 * k] * 8, "chosen": int(rng.integers(0, len(fields))),
                      "logp": float(-rng.random()), "prog": [4 + k, act], "screen": screen}
                if pk is not None:
                    st["peek"] = pk
                steps.append(st)
            cls.games_raw.append({"seed": f"DRT-DEFECT-000-{gi:05d}", "max_floor": 8 + gi, "max_act": act, "won": False,
                                  "steps_rec": steps})
        cls.paths = []
        os.makedirs(os.path.join(cls.td, "games"))
        for g in cls.games_raw:
            p = os.path.join(cls.td, "games", g["seed"] + ".json.gz")
            with gzip.open(p, "wt") as fh:
                json.dump(g, fh)
            cls.paths.append(p)

    @classmethod
    def tearDownClass(cls):
        shutil.rmtree(cls.td, ignore_errors=True)

    _encode = PpoUpdateSpeedTest._encode
    _model = PpoUpdateSpeedTest._model
    _args = PpoUpdateSpeedTest._args

    def _enc4(self, procs=1):
        from laplace.data.catalog import Catalog
        from laplace.rl.ppo_pilot import encode_games

        return encode_games(self.paths, self.vocab, Catalog(self.raw), self.raw, {}, 4, procs=procs)

    def test_store_batch_bitwise_v4(self):
        from laplace.data.catalog import Catalog
        from laplace.models.macro_features import omni_slot_ids
        from laplace.rl.ppo_fast import StepStore
        from laplace.train.train_macro_policy import batch_of

        items, _, table = self._enc4()
        self.assertGreater(len(items), 20)
        self.assertTrue(any(it["screen"] == "card_select" for it in items))
        ctab = table.arrays(Catalog(self.raw), self.vocab)
        rng = np.random.default_rng(1)
        no_pk = [i for i, it in enumerate(items) if not any(np.any(a["a_pkcont"]) or np.any(a["a_rwcont"]) or np.any(a["a_eocont"])
                                                           or np.any(a["a_slcont"]) for a in it["actions"])]
        self.assertTrue(no_pk)
        for omni in (omni_slot_ids(self.vocab, OMNI_V4), omni_slot_ids(self.vocab, "boss"), set()):
            store = StepStore.build(items, ctab, omni)
            full = store.batch(np.arange(len(items)))
            if omni == omni_slot_ids(self.vocab, OMNI_V4):   # v4 新增的键都在、且确实有非零值
                for k in V4_KEYS:
                    self.assertIn(k, full)
                    self.assertTrue(bool(full[k].ne(0).any()), k)
            subsets = [rng.permutation(len(items))[:n] for n in (1, 2, 5, 8, 13, len(items))] + [np.array(no_pk[:4])]
            for ix in subsets:
                ref = batch_of([items[i] for i in ix], ctab, omni, "cpu")
                got = store.batch(ix)
                self.assertEqual(sorted(ref), sorted(got), len(ix))
                for k in ref:
                    self.assertEqual(ref[k].dtype, got[k].dtype, k)
                    self.assertTrue(torch.equal(ref[k], got[k]), (k, len(ix)))

    def test_encode_procs_bitwise_v4(self):
        i1, g1, t1 = self._enc4(1)
        i3, g3, t3 = self._enc4(3)
        self.assertEqual(_same((i1, g1, t1.keys), (i3, g3, t3.keys)), [])
        self.assertTrue(any(a["a_slctok"] > 0 for it in i1 for a in it["actions"]))

    def _update4(self, dropout, **kw):
        from laplace.data.catalog import Catalog
        from laplace.models.macro_features import omni_slot_ids
        from laplace.rl.ppo_pilot import ppo_update

        items, games, table = self._enc4()
        m, opt = self._model(dropout)
        torch.manual_seed(11)
        st = ppo_update(m, opt, items, games, table.arrays(Catalog(self.raw), self.vocab), omni_slot_ids(self.vocab, OMNI_V4),
                        self._args(**kw))
        return m, opt, st

    def test_prebatch_update_bitwise_v4(self):
        m0, _, s0 = self._update4(0.1, prebatch=False)
        m1, _, s1 = self._update4(0.1)
        for k, v in m0.state_dict().items():
            self.assertTrue(torch.equal(v, m1.state_dict()[k]), k)
        self.assertEqual(s0, s1)
        self.assertFalse(all(torch.equal(v, self.state0[k]) for k, v in m1.state_dict().items()))
        # v4 支路的参数确实拿到了梯度、被更新了
        for pre in ("pk_room_emb", "pk_evt_emb", "pk_map_", "pk_rew_", "pk_ev_", "pk_sel_", "anc_", "deck_"):
            names = [k for k in self.state0 if k.startswith(pre)]
            self.assertTrue(names, pre)
            self.assertTrue(any(not torch.equal(m1.state_dict()[k], self.state0[k]) for k in names), pre)

    def test_data_parallel_close_v4(self):
        """共享内存分片路径也带上 v4 键：dropout 关掉时与单进程浮点误差内一致。"""
        m0, _, s0 = self._update4(0.0)
        m1, _, s1 = self._update4(0.0, update_procs=2)
        self.assertEqual(s0["minibatches"], s1["minibatches"])
        for k in ("lp_parity_max_abs", "explained_var"):
            self.assertAlmostEqual(s0[k], s1[k], places=5, msg=k)
        for k in ("policy", "value", "entropy"):
            self.assertAlmostEqual(s0[k], s1[k], places=2, msg=k)


if __name__ == "__main__":
    unittest.main()
