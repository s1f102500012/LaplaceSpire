"""奖励界面的药水取舍交给策略网络（升级 --potion-swap、热启动 rl/potion_bc、PPO 老师 KL）的定向测试：
- 升级前后其它决策逐位相同（torch 与 NumPy）；升级后、热启动前（potion_bc=0）采样端行为等于底座的稀有度规则；
- 热启动只动药水支路：其它决策逐位相同，药水决策学到规则；torch 对 NumPy 的药水决策误差；
- 两步衔接（丢药后必须领那瓶）、keep 不循环；老师标签与规则一致；扩增重算标签；
- 优化器：老参数 Adam 状态保留、药水组单独成组且 lr 倍数生效；PPO 更新带药水步与老师 KL；StepStore 与 batch_of 逐位相同；
- 同价值换法等价：等价类判定、老师目标在等价类里均分、同意率新口径（取最大落在等价类里）。

python3 -m unittest tests.test_potion_policy
"""
import argparse
import copy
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

OMNI_V4 = "boss_dom_elite_omni4"
# 测试目录子集只有普通 / 罕见药水：另把两种改成稀有 / 事件，覆盖 W_P 的四档（10 / 7 / 5 / 0）
RARE, EVENT = "SWIFT_POTION", "WEAK_POTION"
C1, C2, C3, U1, U2 = "COLORLESS_POTION", "DEXTERITY_POTION", "POWER_POTION", "CURE_ALL", "DUPLICATOR"


def _raw(env_raw):
    raw = copy.deepcopy(env_raw)
    for p in raw["potions"]:
        if p["id"] == RARE:
            p["rarity"] = "Rare"
        elif p["id"] == EVENT:
            p["rarity"] = "Event"
    return raw


def _resp(base, slots, rewards, step=1, floor=6):
    """奖励界面的外壳响应：合法动作按外壳 RewardActions 的规则（栏满时药水奖励不列 reward_take、改列 potion_discard；
    关联奖励组的子药水同样被挡）。base：完整观测（编码要用）。"""
    legal, blocked = [], False
    for i, r in enumerate(rewards):
        if r.get("taken"):
            continue
        if r["kind"] == "potion" and None not in slots:
            blocked = True
            continue
        if r["kind"] == "linked":
            for j, x in enumerate(r["rewards"]):
                if x["kind"] == "potion" and None not in slots:
                    blocked = True
                    continue
                legal.append({"index": i, "linkedIndex": j, "key": f"reward:take:{i}:{j}:{x['kind']}", "kind": "reward_take",
                              "rewardKind": x["kind"]})
            continue
        legal.append({"index": i, "key": f"reward:take:{i}:{r['kind']}", "kind": "reward_take", "rewardKind": r["kind"]})
    if blocked:
        legal += [{"slot": s, "potion": p, "key": f"potion:discard:{s}:{p}", "kind": "potion_discard"} for s, p in enumerate(slots) if p]
    legal.append({"key": "reward:proceed", "kind": "reward_proceed"})
    obs = copy.deepcopy(base)
    obs["step"] = step
    obs["screenKind"] = "rewards"
    obs["run"]["floor"] = floor
    obs["player"]["potionSlots"] = list(slots)
    obs["screen"] = {"kind": "rewards", "depth": 1, "terminal": True, "rewards": copy.deepcopy(rewards)}
    return {"observation": obs, "legal_actions": legal, "screen": "rewards"}


def _drive(pol, base, slots, rewards, cap=20):
    """照外壳语义执行策略选的动作，直到 reward:proceed；返回 (动作序列, 最后的药水栏)。"""
    slots, rewards, keys = list(slots), copy.deepcopy(rewards), []
    for step in range(cap):
        k = pol.act(_resp(base, slots, rewards, step))
        keys.append(k)
        if k == "reward:proceed":
            return keys, slots
        parts = k.split(":")
        if parts[0] == "potion":
            slots[int(parts[2])] = None
        else:
            r = rewards[int(parts[2])]
            if r["kind"] == "linked":
                r["taken"] = True
                r = r["rewards"][int(parts[3])]
            r["taken"] = True
            if r["kind"] == "potion":
                slots[slots.index(None)] = r["potion"]
    raise AssertionError(f"{cap} 步内没离开奖励界面：{keys}")


# 决策点的各种情形（栏、奖励）：同稀有度、事件药水、多瓶、关联组、栏数 2~4
SCENES = [
    ([C1, C2, C3], [{"kind": "gold", "taken": True}, {"kind": "potion", "potion": RARE, "taken": False}]),
    ([U1, C1, C2], [{"kind": "potion", "potion": C3, "taken": False}]),
    ([U1, U2], [{"kind": "potion", "potion": EVENT, "taken": False}]),
    ([C1, C2], [{"kind": "potion", "potion": U1, "taken": False}, {"kind": "card", "cards": [], "taken": True},
                {"kind": "potion", "potion": RARE, "taken": False}]),
    ([EVENT, U1, C2], [{"kind": "potion", "potion": C1, "taken": False}]),
    ([RARE, U1, U2, C3], [{"kind": "linked", "taken": False, "rewards": [{"kind": "potion", "potion": U2, "taken": False},
                                                                          {"kind": "potion", "potion": RARE, "taken": False}]}]),
    ([U1, U2, RARE], [{"kind": "potion", "potion": U1, "taken": False}]),
    ([C2, EVENT], [{"kind": "potion", "potion": EVENT, "taken": False}, {"kind": "potion", "potion": C3, "taken": False}]),
]


@unittest.skipUnless(HAVE_TORCH, "需要 numpy + torch")
class PotionPolicyTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        from laplace.rl.ppo_pilot import load_ckpt, save_ckpt, upgrade_ckpt
        from tests.test_macro_oracle import make_obs
        from tests.test_policy_inputs4 import UpgradeV4Test
        from tests.test_ppo_pilot import _dread_obs

        warnings.simplefilter("ignore")
        UpgradeV4Test.setUpClass()
        cls.U = UpgradeV4Test
        cls.env = UpgradeV4Test.env
        cls.raw = _raw(cls.env.raw)
        cls.td = tempfile.mkdtemp()
        # v4 检查点：v4 支路给非零值、优化器走一步（所有参数都有 Adam 状态），模拟训练过的 r046
        m4, v4, cv, ex = load_ckpt(UpgradeV4Test.v4)
        torch.manual_seed(11)
        with torch.no_grad():
            for p in m4.parameters():
                p.add_(0.02 * torch.randn_like(p))
        opt = torch.optim.AdamW([p for p in m4.parameters() if p.requires_grad], lr=1e-3)
        sum(p.sum() for p in m4.parameters()).backward()
        opt.step()
        m4.zero_grad()
        cls.v4 = os.path.join(cls.td, "r046")
        save_ckpt(cls.v4, m4, v4, cv, ex, opt)
        cls.v5 = os.path.join(cls.td, "r046-v5")
        cls.rep = upgrade_ckpt(cls.v4, cls.v5, OMNI_V4, potion=True, potion_round0=46)
        cls.base = _dread_obs(make_obs(floor=6))
        cls.bc = os.path.join(cls.td, "r046-v5-bc")
        cls._make_bc()

    @classmethod
    def tearDownClass(cls):
        shutil.rmtree(cls.td, ignore_errors=True)

    # ------------------------------------------------------------ 辅助

    @classmethod
    def _recs(cls, scenes=SCENES, extra_floors=(6, 20, 40)):
        """规则当老师：每个情形在不同层数各记一条（{obs, keys, fields, teacher, tel}，与 NeuralPolicy.potion_log 同格式）。"""
        from laplace.policies.neural import NeuralPolicy

        out = []
        for fl in extra_floors:
            for slots, rewards in scenes:
                pol = NeuralPolicy(f"Neural:{cls.v5}/policy@tau=1", cls.raw, seed="T", scorer=cls._scorer(cls.v5))
                pol.potion_record = True
                pol.act(_resp(cls.base, slots, rewards, floor=fl))
                out += [dict(r, seed=f"S-{fl}-{len(out)}") for r in pol.potion_log]
        return out

    @classmethod
    def _scorer(cls, d):
        from laplace.models.policy_np import load_policy

        return load_policy(os.path.join(d, "policy"), catalog=cls.raw)

    @classmethod
    def _enc(cls, vocab, recs, table=None):
        from laplace.data.catalog import Catalog
        from laplace.models.macro_features import CardTable
        from laplace.rl.potion_bc import encode_items
        from laplace.search.scoring import Cat

        table = table or CardTable()
        return encode_items(recs, Catalog(cls.raw), vocab, table, Cat(cls.raw), Cat(cls.raw), 4), table

    @classmethod
    def _make_bc(cls):
        """热启动：规则标签 + 扩增，只训药水支路，写 potion_bc=1 的检查点。"""
        from laplace.data.catalog import Catalog
        from laplace.models.macro_features import omni_slot_ids
        from laplace.policies.heuristic import Catalog as HCatalog
        from laplace.rl.potion_bc import augment, potion_pool, train_bc
        from laplace.rl.ppo_pilot import load_ckpt, save_ckpt

        m, v, cv, ex = load_ckpt(cls.v5)
        recs = cls._recs()
        rng = np.random.default_rng(0)
        value = HCatalog(cls.raw).potion_value
        aug = [x for r in recs for _ in range(12) for x in (augment(r, potion_pool(cls.raw), value, rng),) if x is not None]
        cls.n_recs, cls.n_aug = len(recs), len(aug)
        items, table = cls._enc(v, recs + aug)
        cls.frozen0 = {n: p.detach().clone() for n, p in m.named_parameters()}
        torch.manual_seed(0)
        cls.bc_hist = train_bc(m, items, table.arrays(Catalog(cls.raw), v), omni_slot_ids(v, OMNI_V4), epochs=40, lr=1e-2, bs=64, seed=0)
        save_ckpt(cls.bc, m, v, cv, dict(ex, potion_bc=1))
        shutil.copy2(os.path.join(cls.v5, "optim.pt"), os.path.join(cls.bc, "optim.pt"))

    def _fwd(self, d, case, ver=4):
        from laplace.rl.ppo_pilot import load_ckpt

        m, v, _, _ = load_ckpt(d)
        with torch.no_grad():
            return self.U._fwd(m, v, ver, OMNI_V4, case)

    # ------------------------------------------------------------ 升级

    def test_upgrade_report_vocab_meta(self):
        from laplace.models.policy_features import POTION_ACTION_KINDS
        from laplace.rl.ppo_pilot import load_ckpt

        self.assertEqual(self.rep["added"], ["potion_swap"])
        self.assertEqual((self.rep["params_new"] - self.rep["params_old"]), 3)
        m4, v4, _, e4 = load_ckpt(self.v4)
        m5, v5, _, e5 = load_ckpt(self.v5)
        self.assertEqual(v5.tables["a_kind"], v4.tables["a_kind"] + POTION_ACTION_KINDS)
        self.assertEqual({k: t for k, t in v5.tables.items() if k != "a_kind"}, {k: t for k, t in v4.tables.items() if k != "a_kind"})
        self.assertEqual((e5["potion_swap"], e5["potion_bc"], e5["potion_round0"], e5["feat_ver"], e5["omni"]), (1, 0, 46, 4, OMNI_V4))
        self.assertEqual((e5["side_groups"], e5["v4_groups"]), (e4["side_groups"], e4["v4_groups"]))
        meta = json.load(open(os.path.join(self.v5, "policy.json")))
        self.assertEqual((meta["potion_swap"], meta["potion_bc"]), (1, 0))
        self.assertNotIn("potion_swap", json.load(open(os.path.join(self.v4, "policy.json"))))   # 旧检查点的导出不带这两项
        self.assertFalse(self._scorer(self.v5).potion_decisions)
        self.assertTrue(self._scorer(self.bc).potion_decisions)
        with self.assertRaises(SystemExit):                      # 已经加过
            from laplace.rl.ppo_pilot import upgrade_ckpt
            upgrade_ckpt(self.v5, os.path.join(self.td, "again"), OMNI_V4, potion=True)

    def test_other_decisions_bitwise_upgrade_and_bc(self):
        """r046 → v5（零初始化）→ 热启动：其它决策的 logp / value 逐位相同（torch），NumPy 推理端也逐位相同。"""
        for c in self.U.cases:
            a = self._fwd(self.v4, c)
            for d in (self.v5, self.bc):
                b = self._fwd(d, c)
                self.assertTrue(torch.equal(a["logp"], b["logp"]), (d, c[1]))
                self.assertTrue(torch.equal(a["value"], b["value"]), (d, c[1]))
        from laplace.data.policy_dataset import decision_view
        s4, s5, sb = self._scorer(self.v4), self._scorer(self.v5), self._scorer(self.bc)
        for obs, screen, legal, pk in self.U.cases:
            (keys, fields, _), _ = decision_view(screen, obs.get("screen") or {}, legal)
            p4 = s4(obs, screen, keys, fields, tel=[0.1] * 8, peek=pk)
            self.assertEqual(p4, s5(obs, screen, keys, fields, tel=[0.1] * 8, peek=pk), screen)
            self.assertEqual(p4, sb(obs, screen, keys, fields, tel=[0.1] * 8, peek=pk), screen)
        # 热启动只动了药水支路
        from laplace.rl.ppo_pilot import load_ckpt
        from laplace.models.macro_policy import POTION_MODULES
        mb, _, _, _ = load_ckpt(self.bc)
        for n, p in mb.named_parameters():
            if n.split(".")[0] in POTION_MODULES:
                if n != "a_kind_ext.weight":
                    self.assertFalse(torch.equal(p, self.frozen0[n]), n)
            else:
                self.assertTrue(torch.equal(p, self.frozen0[n]), n)
        self.assertEqual(float(mb.a_kind_ext.weight[0].abs().sum()), 0.0)      # 补齐行恒 0（旧种类走这一行）

    # ------------------------------------------------------------ 采样端

    def test_bc0_behaves_as_rule(self):
        """升级后、热启动前：NeuralPolicy 的奖励界面动作与底座的稀有度规则逐个相同（不出药水策略步）。"""
        from laplace.policies.heuristic import HeuristicPolicy
        from laplace.policies.neural import NeuralPolicy

        for slots, rewards in SCENES:
            pol = NeuralPolicy(f"Neural:{self.v5}/policy@tau=1", self.raw, seed="T", scorer=self._scorer(self.v5))
            a = _drive(pol, self.base, slots, rewards)
            b = _drive(HeuristicPolicy("Balanced", self.raw, seed="T"), self.base, slots, rewards)
            self.assertEqual(a, b, slots)
            self.assertEqual(pol.stats["policy_step:rewards"], 0)

    def test_teacher_equals_rule(self):
        """potion_teacher 在候选上的选择 = 规则真正走出的第一步（丢哪一栏、接着领哪一个；或直接离开）。"""
        from laplace.policies.heuristic import HeuristicPolicy

        recs = self._recs(extra_floors=(6,))
        self.assertEqual(len(recs), len(SCENES))
        for r, (slots, rewards) in zip(recs, SCENES):
            keys, _ = _drive(HeuristicPolicy("Balanced", self.raw, seed="T"), self.base, slots, rewards)
            f = r["fields"][r["teacher"]]
            if f["cat"] == "potion_keep":
                self.assertEqual(keys[0], "reward:proceed", slots)
            else:
                self.assertEqual(keys[0], f"potion:discard:{f['slot']}:{f['old']}", slots)
                self.assertTrue(keys[1].startswith(f"reward:take:{f['i']}:" + ("" if f["j"] is None else f"{f['j']}:")), keys)
        self.assertEqual([r["fields"][r["teacher"]]["cat"] for r in recs],
                         ["potion_swap", "potion_keep", "potion_keep", "potion_swap", "potion_swap", "potion_swap", "potion_keep",
                          "potion_swap"])

    def test_augment_relabels(self):
        from laplace.data.policy_dataset import potion_teacher
        from laplace.policies.heuristic import Catalog as HCatalog, HeuristicPolicy
        from laplace.rl.potion_bc import augment, potion_pool

        value = HCatalog(self.raw).potion_value
        rng = np.random.default_rng(3)
        n_keep = n = 0
        for r in self._recs(extra_floors=(6,)):
            for _ in range(20):
                x = augment(r, potion_pool(self.raw), value, rng)
                self.assertEqual(x["teacher"], potion_teacher(x["fields"]))
                # 与底座在换过 ID 的观测上重新判定的候选一致
                o = x["obs"]
                base = HeuristicPolicy("Balanced", self.raw, seed="T")
                from laplace.data.policy_dataset import potion_fields
                _, f2 = potion_fields(o, base.potion_pending(o), value)
                self.assertEqual(f2, x["fields"])
                n += 1
                n_keep += x["fields"][x["teacher"]]["cat"] == "potion_keep"
        self.assertTrue(0 < n_keep < n, (n_keep, n))

    def test_bc_agreement_and_np_parity(self):
        """热启动后药水决策取最大与规则一致；torch 对 NumPy 的药水决策误差。"""
        from laplace.data.catalog import Catalog
        from laplace.models.macro_features import omni_slot_ids
        from laplace.rl.potion_bc import agreement
        from laplace.rl.ppo_pilot import load_ckpt
        from laplace.train.train_macro_policy import batch_of

        self.assertLess(self.bc_hist[-1], self.bc_hist[0])
        m, v, _, _ = load_ckpt(self.bc)
        recs = self._recs(extra_floors=(6, 13, 30))
        items, table = self._enc(v, recs)
        ag, lp = agreement(m, items, table.arrays(Catalog(self.raw), v), omni_slot_ids(v, OMNI_V4))
        self.assertGreaterEqual(ag, 0.95, (ag, lp))
        sc = self._scorer(self.bc)
        worst = 0.0
        with torch.no_grad():
            for r, it in zip(recs, items):
                lt = m(batch_of([it], table.arrays(Catalog(self.raw), v), omni_slot_ids(v, OMNI_V4), "cpu"))["logp"][0, :len(r["keys"])]
                p = sc(r["obs"], "rewards", r["keys"], r["fields"], tel=r["tel"])
                worst = max(worst, float(np.abs(np.log(p) - lt.numpy()).max()))
        print(f"\n[药水取舍 torch 对 NumPy] {len(recs)} 步，最大对数概率差 {worst:.2e}；热启动同意率 {ag:.3f}（{self.n_recs} 真实 + {self.n_aug} 扩增）")
        self.assertLess(worst, 1e-5)

    def test_neural_two_step_and_keep(self):
        """potion_bc=1：swap 的下一步领的就是那瓶（不让底座按价值领别的）；keep 直接离开；不循环；步记录带 fields。"""
        from laplace.policies.neural import NeuralPolicy

        for tau in (0, 1):
            for k, (slots, rewards) in enumerate(SCENES):
                pol = NeuralPolicy(f"Neural:{self.bc}/policy@tau={tau}", self.raw, seed=f"T{k}", scorer=self._scorer(self.bc))
                keys, _ = [], None
                sl, rw = list(slots), copy.deepcopy(rewards)
                for step in range(20):
                    resp = _resp(self.base, sl, rw, step)
                    key = pol.act(resp)
                    ex = pol.step_extra()["pol"]
                    keys.append(key)
                    if ex.get("policy_step"):
                        self.assertEqual(ex["keys"][0].split(":")[0], "potion")
                        self.assertTrue(all(f["cat"] in ("potion_swap", "potion_keep") for f in ex["fields"]))
                        f = ex["fields"][ex["chosen"]]
                        if f["cat"] == "potion_swap":
                            self.assertEqual(key, f"potion:discard:{f['slot']}:{f['old']}")
                            want = (f["i"], f["j"])
                    elif keys[-2:-1] and keys[-2].startswith("potion:discard"):
                        a = next(x for x in resp["legal_actions"] if x["key"] == key)
                        self.assertEqual((a["index"], a.get("linkedIndex")), want, keys)
                    if key == "reward:proceed":
                        break
                    parts = key.split(":")
                    if parts[0] == "potion":
                        sl[int(parts[2])] = None
                    else:
                        r = rw[int(parts[2])]
                        if r["kind"] == "linked":
                            r["taken"] = True
                            r = r["rewards"][int(parts[3])]
                        r["taken"] = True
                        if r["kind"] == "potion":
                            sl[sl.index(None)] = r["potion"]
                self.assertEqual(keys[-1], "reward:proceed", keys)
                self.assertEqual(pol.stats["potion_take_missing"], 0)
                self.assertGreaterEqual(pol.stats["policy_step:rewards"], 1)
                self.assertEqual(pol.stats["potion_swap"], pol.stats["potion_take"])

    def test_beam_actor_same_as_rollout(self):
        """束搜索 --policy-actor 的策略状态（search/policy_actor，ActorScorer 包一层）与 rollout 的 NeuralPolicy(tau=0)
        在药水取舍上逐步相同（potion_bc=1 时交给策略头）。"""
        from laplace.policies.neural import NeuralPolicy
        from laplace.search import policy_actor as PA

        def play(act):
            out = []
            for k, (slots, rewards) in enumerate(SCENES):
                sl, rw = list(slots), copy.deepcopy(rewards)
                for step in range(20):
                    key = act(k, _resp(self.base, sl, rw, step))
                    out.append(key)
                    if key == "reward:proceed":
                        break
                    parts = key.split(":")
                    if parts[0] == "potion":
                        sl[int(parts[2])] = None
                        continue
                    r = rw[int(parts[2])]
                    if r["kind"] == "linked":
                        r["taken"] = True
                        r = r["rewards"][int(parts[3])]
                    r["taken"] = True
                    if r["kind"] == "potion":
                        sl[sl.index(None)] = r["potion"]
            return out

        sc = self._scorer(self.bc)
        refs, actors = {}, {}
        ref = play(lambda k, resp: refs.setdefault(k, NeuralPolicy("Neural:x@tau=0", self.raw, seed=f"T{k}", scorer=sc)).act(resp))
        beam = play(lambda k, resp: PA.act(actors.setdefault(k, PA.new_actor(sc, self.raw, f"T{k}")), resp)[0])
        self.assertEqual(beam, ref)
        self.assertTrue(all(a.potion_on for a in actors.values()))
        self.assertEqual(sum(a.stats["policy_step:rewards"] for a in actors.values()),
                         sum(a.stats["policy_step:rewards"] for a in refs.values()))
        self.assertGreater(sum(a.stats["policy_step:rewards"] for a in actors.values()), 0)

    # ------------------------------------------------------------ 学习端

    def test_optimizer_groups_and_state(self):
        from laplace.rl.ppo_pilot import load_ckpt, load_optim, make_opt

        old = torch.load(os.path.join(self.v4, "optim.pt"))
        sd = torch.load(os.path.join(self.v5, "optim.pt"))
        self.assertEqual(len(old["param_groups"]), 1)
        self.assertEqual([len(g["params"]) for g in sd["param_groups"]], [self.rep["params_old"], 3])
        self.assertTrue(sd["param_groups"][1].get("potion"))
        self.assertEqual(len(sd["state"]), len(old["state"]))
        for i, st in old["state"].items():
            for k, t in st.items():
                self.assertTrue(torch.equal(t, sd["state"][i][k]), (i, k))
        m, _, _, _ = load_ckpt(self.v5)
        names = [n for n, p in m.named_parameters() if p.requires_grad]
        self.assertEqual(names[-3:], ["a_kind_ext.weight", "ps_proj.weight", "ps_cont.weight"])
        opt = make_opt(m, 3e-5, 0.0, 10.0)
        hp = load_optim(opt, os.path.join(self.v5, "optim.pt"), 3e-5, 0.0, potion_mult=10.0)
        self.assertIsNotNone(hp)
        np.testing.assert_allclose([g["lr"] for g in opt.param_groups], [3e-5, 3e-4], rtol=1e-12)
        gp = opt.param_groups[1]
        self.assertEqual(sum(1 for p in gp["params"] if p in opt.state), 0)          # 新参数无状态
        self.assertEqual(sum(1 for p in opt.param_groups[0]["params"] if p in opt.state), len(old["state"]))
        # 退火段结束：倍数回到 1；分组不同的状态（平铺一组 → 两组）也能接上
        opt = make_opt(m, 3e-5, 0.0, 1.0)
        load_optim(opt, os.path.join(self.v5, "optim.pt"), 3e-5, 0.0, potion_mult=1.0)
        np.testing.assert_allclose([g["lr"] for g in opt.param_groups], [3e-5, 3e-5], rtol=1e-12)
        flat = torch.optim.AdamW([p for p in m.parameters() if p.requires_grad], lr=1e-4)
        flat.load_state_dict({"state": sd["state"], "param_groups": [dict(sd["param_groups"][0], params=list(range(len(names))))]})
        p_flat = os.path.join(self.td, "flat-optim.pt")
        torch.save(flat.state_dict(), p_flat)
        opt = make_opt(m, 3e-5, 0.0, 10.0)
        load_optim(opt, p_flat, 3e-5, 0.0, potion_mult=10.0)
        np.testing.assert_allclose([g["lr"] for g in opt.param_groups], [3e-5, 3e-4], rtol=1e-12)

    def test_potion_schedule(self):
        from laplace.rl.ppo_pilot import NEW_RUN_DEFAULTS, potion_schedule

        a = argparse.Namespace(**{k: NEW_RUN_DEFAULTS[k] for k in ("potion_lr_mult", "potion_boost_rounds", "potion_kl_coef",
                                                                   "potion_kl_rounds")})
        got = [potion_schedule(a, {"potion_swap": 1, "potion_round0": 46}, k) for k in (46, 47, 50, 51, 60)]
        self.assertEqual([g[0] for g in got], [10.0, 10.0, 10.0, 1.0, 1.0])
        self.assertEqual([round(g[1], 6) for g in got], [0.1, 0.08, 0.02, 0.0, 0.0])
        self.assertEqual(potion_schedule(a, {}, 46), (1.0, 0.0))          # 没有药水支路的检查点

    def test_teacher_kl(self):
        from laplace.rl.ppo_pilot import teacher_kl

        valid = torch.tensor([[True, True, True, False], [True, True, False, False]])
        t = torch.tensor([1, 0])
        eps = 0.1
        q = torch.tensor([[eps / 3, 1 - eps + eps / 3, eps / 3, 0.0], [1 - eps + eps / 2, eps / 2, 0.0, 0.0]])
        lq = torch.where(valid, torch.log(q.clamp_min(1e-30)), torch.full_like(q, -1e9))
        self.assertLess(abs(float(teacher_kl(lq, valid, t, eps))), 1e-6)
        lp = torch.log_softmax(torch.where(valid, torch.zeros(2, 4), torch.full((2, 4), -1e9)), -1)
        want = float(((q * (torch.log(q.clamp_min(1e-30)) - lp)) * valid).sum(-1).mean())
        self.assertAlmostEqual(float(teacher_kl(lp, valid, t, eps)), want, places=5)

    # ------------------------------------------------------------ 同价值换法等价

    def test_potion_equiv_classes(self):
        """等价类：swap 与「同一瓶新药水、丢的那瓶价值相同」的 swap 等价，keep 只与 keep 等价；位掩码与目标分布均分。"""
        from laplace.data.policy_dataset import (POTION_SMOOTH, mask_indices, potion_equiv, potion_teacher, potion_teacher_dist,
                                                 potion_teacher_mask)

        sw = lambda new, old, vn, vo, s: {"cat": "potion_swap", "new": new, "old": old, "v_new": vn, "v_old": vo, "slot": s,
                                          "i": 0, "j": None, "n_slots": 3}
        # 栏：A(5) B(5) C(7)；被挡：R(10)、U(7)
        f = [sw("R", "A", 10, 5, 0), sw("R", "B", 10, 5, 1), sw("R", "C", 10, 7, 2),
             sw("U", "A", 7, 5, 0), sw("U", "B", 7, 5, 1), sw("U", "C", 7, 7, 2),
             {"cat": "potion_keep", "new": "R", "old": "A", "v_new": 10, "v_old": 5, "n_slots": 3}]
        self.assertEqual(potion_teacher(f), 0)                         # 规则丢栏号最小的 A
        self.assertEqual(potion_equiv(f, 0), [0, 1])                   # 丢 B（同价值）等价；丢 C、拿 U 都不等价
        self.assertEqual(potion_equiv(f, 1), [0, 1])
        self.assertEqual(potion_equiv(f, 3), [3, 4])
        self.assertEqual(potion_equiv(f, 2), [2])
        self.assertEqual(potion_equiv(f, 6), [6])
        self.assertEqual(potion_teacher_mask(f), 0b11)
        self.assertEqual(mask_indices(0b1010), [1, 3])
        d = potion_teacher_dist(f)
        self.assertAlmostEqual(sum(d), 1.0, places=12)
        e = POTION_SMOOTH / len(f)
        for i, p in enumerate(d):
            self.assertAlmostEqual(p, e + ((1 - POTION_SMOOTH) / 2 if i in (0, 1) else 0.0), places=12)
        # 规则选 keep：等价类只有 keep；没有候选的步掩码为 0
        fk = [sw("U", "A", 7, 7, 0), sw("U", "B", 7, 10, 1), {"cat": "potion_keep", "new": "U", "old": "A", "v_new": 7, "v_old": 7}]
        self.assertEqual((potion_teacher(fk), potion_teacher_mask(fk)), (2, 0b100))
        self.assertEqual(potion_equiv(fk, 0), [0])
        self.assertEqual((potion_teacher_mask([]), potion_teacher_dist([])), (0, None))
        # 真实情形：三瓶普通药水全在栏里、来一瓶稀有 → 丢哪一瓶普通的都等价
        r = self._recs(extra_floors=(6,))[0]
        self.assertEqual([r["fields"][i]["old"] for i in mask_indices(potion_teacher_mask(r["fields"]))], [C1, C2, C3])

    def test_teacher_kl_equiv(self):
        """老师 KL 的目标在等价类里均分（= potion_teacher_dist）；单个下标仍按单元素类。"""
        from laplace.data.policy_dataset import potion_teacher_dist
        from laplace.rl.ppo_fast import mask_bool, teacher_masks
        from laplace.rl.ppo_pilot import teacher_bool, teacher_kl

        sw = lambda new, old, vo, s: {"cat": "potion_swap", "new": new, "old": old, "v_new": 10, "v_old": vo, "slot": s}
        f = [sw("R", "A", 5, 0), sw("R", "B", 5, 1), sw("R", "C", 7, 2), {"cat": "potion_keep", "new": "R", "old": "A"}]
        q = torch.tensor([potion_teacher_dist(f, 0.1) + [0.0]], dtype=torch.float64)
        valid = torch.tensor([[True] * 4 + [False]])
        self.assertTrue(np.array_equal(teacher_masks([{"teacher_mask": 0b11}, {"teacher": 2}, {"teacher": -1}, {}]), [3, 4, 0, 0]))
        self.assertTrue(np.array_equal(mask_bool([0b101], 4), [[True, False, True, False]]))
        tm = teacher_bool(np.array([0b11]), 5)
        lq = torch.where(valid, torch.log(q.clamp_min(1e-300)), torch.full_like(q, -1e9))
        self.assertLess(abs(float(teacher_kl(lq, valid, tm, 0.1))), 1e-12)
        lp = torch.log_softmax(torch.where(valid, torch.zeros(1, 5, dtype=torch.float64), torch.full((1, 5), -1e9, dtype=torch.float64)), -1)
        want = float(((q * (torch.log(q.clamp_min(1e-300)) - lp)) * valid).sum(-1).mean())
        self.assertAlmostEqual(float(teacher_kl(lp, valid, tm, 0.1)), want, places=10)
        self.assertGreater(float(teacher_kl(lq, valid, torch.tensor([0]), 0.1)), 1e-3)   # 单元素类的目标不同

    def test_agreement_equiv(self):
        """同意率新口径：取最大落在老师等价类里（丢同价值的另一栏）算一致；strict=True 是旧口径。"""
        from laplace.data.catalog import Catalog
        from laplace.data.policy_dataset import mask_indices
        from laplace.models.macro_features import omni_slot_ids
        from laplace.rl.potion_bc import agreement
        from laplace.rl.ppo_pilot import load_ckpt

        _, v, _, _ = load_ckpt(self.v5)
        recs = self._recs(extra_floors=(6,))
        items, table = self._enc(v, recs)
        multi = [k for k, it in enumerate(items) if len(mask_indices(it["teacher_mask"])) > 1]
        self.assertTrue(multi)
        for it in items:
            self.assertEqual(it["chosen"], mask_indices(it["teacher_mask"])[0])   # 规则执行的是类里栏号最小的那个

        class Fake:
            """取最大固定在 pick[k]（其余候选均分剩下的概率）。"""
            def __init__(self, pick):
                self.pick, self.k = pick, 0

            def eval(self):
                return self

            def __call__(self, b):
                B, M = b["a_valid"].shape
                lg = torch.where(b["a_valid"], torch.zeros(B, M), torch.full((B, M), -1e9))
                for r in range(B):
                    lg[r, self.pick[self.k + r]] = 3.0
                self.k += B
                return {"logp": torch.log_softmax(lg, -1)}

        ctab, omni = table.arrays(Catalog(self.raw), v), omni_slot_ids(v, OMNI_V4)
        last = [mask_indices(it["teacher_mask"])[-1] for it in items]             # 类里最后一个（多元素类 ≠ 规则执行的）
        ag, lp = agreement(Fake(last), items, ctab, omni)
        ags, _ = agreement(Fake(last), items, ctab, omni, strict=True)
        self.assertEqual(ag, 1.0)
        self.assertAlmostEqual(ags, 1 - len(multi) / len(items), places=12)
        keep = [len(r["fields"]) - 1 for r in recs]
        n_keep_t = sum(r["fields"][r["teacher"]]["cat"] == "potion_keep" for r in recs)
        self.assertAlmostEqual(agreement(Fake(keep), items, ctab, omni)[0], n_keep_t / len(items), places=12)
        self.assertLess(lp, 0.0)

    def test_ppo_update_with_potion_steps(self):
        """PPO 更新：药水步与其它步混在一批，StepStore 与 batch_of 的 logp 逐位相同；老师 KL 有值、只给药水组梯度不会出错。"""
        from laplace.data.catalog import Catalog
        from laplace.data.policy_dataset import decision_view, mask_indices, potion_teacher, potion_teacher_mask
        from laplace.models.macro_features import CardTable, omni_slot_ids
        from laplace.models.policy_features import encode_policy_step
        from laplace.rl.ppo_fast import StepStore
        from laplace.rl.ppo_pilot import forward_all, load_ckpt, load_optim, make_opt, ppo_update
        from laplace.search.scoring import Cat

        m, v, _, _ = load_ckpt(self.bc)
        cat = Catalog(self.raw)
        table = CardTable()
        items = []
        recs = self._recs(extra_floors=(6, 20))
        for gi in range(4):
            lo = len(items)
            for obs, screen, legal, pk in self.U.cases[:5]:
                (keys, fields, _), _ = decision_view(screen, obs.get("screen") or {}, legal)
                st, acts = encode_policy_step(obs, fields, [0.1] * 8, cat, v, table, Cat(self.raw), Cat(self.raw), ver=4, peek=pk)
                items.append({"state": st, "actions": acts, "chosen": gi % len(acts), "r": 0.0, "game": gi, "screen": screen})
            for r in recs[gi * 4:gi * 4 + 4]:
                st, acts = encode_policy_step(r["obs"], r["fields"], r["tel"], cat, v, table, Cat(self.raw), Cat(self.raw), ver=4)
                items.append({"state": st, "actions": acts, "chosen": (gi + 1) % len(acts), "r": 0.0, "game": gi, "screen": "rewards",
                              "teacher": potion_teacher(r["fields"]), "teacher_mask": potion_teacher_mask(r["fields"])})
            items[-1]["r"] = 1.0 if gi % 2 else -1.0
        ctab = table.arrays(cat, v)
        omni = omni_slot_ids(v, OMNI_V4)
        lp_a, _ = forward_all(m, items, ctab, omni)
        lp_b, _ = forward_all(m, items, ctab, omni, store=StepStore.build(items, ctab, omni))
        self.assertTrue(np.array_equal(lp_a, lp_b))
        for it, lp in zip(items, lp_a):
            it["logp_old"] = float(lp)
        games = [{"seed": f"G{gi}", "lo": 9 * gi, "hi": 9 * gi + 9, "ret": 0.0} for gi in range(4)]
        a = argparse.Namespace(lr=3e-5, wd=0.0, epochs=2, minibatch=16, clip=0.2, lam=0.95, vf_coef=0.5, ent_coef=0.006, target_kl=0.0,
                               max_grad_norm=1.0, norm_adv=True, seed=7, prebatch=True, update_procs=1, potion_kl_now=0.1)
        opt = make_opt(m, a.lr, a.wd, 10.0)
        load_optim(opt, os.path.join(self.bc, "optim.pt"), a.lr, a.wd, potion_mult=10.0)
        st = ppo_update(m, opt, items, games, ctab, omni, a)
        self.assertLess(st["lp_parity_max_abs"], 1e-6)
        self.assertEqual(st["potion"]["n_steps"], 16)
        pot = [it for it in items if it.get("teacher_mask")]
        want = np.mean([it["chosen"] in mask_indices(it["teacher_mask"]) for it in pot])     # 新口径：落在等价类里
        self.assertAlmostEqual(st["potion"]["sampled_agree"], want, places=12)
        self.assertNotEqual(want, np.mean([it["chosen"] == it["teacher"] for it in pot]))
        self.assertGreater(st["potion"]["teacher_kl"], 0.0)
        self.assertIsNotNone(st["potion"]["argmax_agree"])
        self.assertTrue(all(p in opt.state for p in opt.param_groups[1]["params"]))     # 药水组第一次有了 Adam 状态
        a.update_procs = 2
        with self.assertRaises(SystemExit):
            ppo_update(m, opt, items, games, ctab, omni, a)


if __name__ == "__main__":
    unittest.main()
