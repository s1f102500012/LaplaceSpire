"""策略输入 v3（前方首领旁路：槽 0 第二幕首领、槽 1 第三幕第一只首领；omni = boss_dom_elite_ahead）的定向测试：
ahead_boss_ids 的取值规则（槽 0 只在第一幕非空；槽 1 只在第一 / 二幕且有第三幕第二只首领时非空；标准模式槽 1 为 0、槽 0 照给；
全知消融全 0）、v2 → v3 与 v1 → v3 升级前后输出严格相同（torch 与 npz）、新支路有梯度且训练后能存能读、优化器状态扩张、
v2 检查点不升级时照常加载（导出不写 ahead_side、feat_ver 仍是 2）、置零消融的 zero_ahead 一臂。

python -m unittest tests.test_policy_inputs3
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

    HAVE_NP = True
except ImportError:
    HAVE_NP = False
try:
    import torch

    HAVE_TORCH = True
except ImportError:
    HAVE_TORCH = False

OMNI_V3 = "boss_dom_elite_ahead"
# 测试目录里只有三只首领：第一幕 CEREMONIAL_BEAST、第二幕 THE_KIN、第三幕第一只 VANTOM、第三幕第二只 CEREMONIAL_BEAST
ACT2_BOSS, ACT3_BOSS, ACT3_SECOND = "THE_KIN_BOSS", "VANTOM_BOSS", "CEREMONIAL_BEAST_BOSS"


def _with_act(o, act, second=True):
    """改幕号并定好各幕首领；second=False 去掉第三幕第二只首领（标准模式）。"""
    o = copy.deepcopy(o)
    o["run"]["act"] = act
    acts = o["omniscient"]["acts"]
    acts[0]["boss"] = "CEREMONIAL_BEAST_BOSS"
    acts[1]["boss"] = ACT2_BOSS
    acts[2]["boss"] = ACT3_BOSS
    acts[2]["secondBoss"] = ACT3_SECOND if second else None
    return o


@unittest.skipUnless(HAVE_NP, "需要 numpy")
class AheadBossIdsTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        from tests.test_macro_policy import _Env

        warnings.simplefilter("ignore")
        cls.env = _Env(False)

    def test_rules(self):
        from laplace.models.macro_features import ahead_boss_ids
        from tests.test_macro_oracle import make_obs

        v = self.env.vocab
        b2, b3 = v.entity("ENC", ACT2_BOSS), v.entity("ENC", ACT3_BOSS)
        self.assertTrue(b2 > 1 and b3 > 1 and b2 != b3)   # 都在词表里（不是 PAD / UNK）
        base = make_obs(floor=4)
        f = lambda o: list(ahead_boss_ids(o, v))
        self.assertEqual(f(_with_act(base, 1)), [b2, b3])
        self.assertEqual(f(_with_act(base, 2)), [0, b3])              # 第二幕：第二幕首领已是 act_boss
        self.assertEqual(f(_with_act(base, 3)), [0, 0])               # 第三幕：第三幕第一只已是 act_boss
        self.assertEqual(f(_with_act(base, 1, second=False)), [b2, 0])  # 标准模式：final_boss 就是第三幕首领；第二幕首领照给
        self.assertEqual(f(_with_act(base, 2, second=False)), [0, 0])
        o = _with_act(base, 1)
        o["omniscient"]["acts"] = o["omniscient"]["acts"][:2]
        self.assertEqual(f(o), [b2, 0])
        o = _with_act(base, 1)
        o["omniscient"]["acts"][2]["boss"] = None
        o["omniscient"]["acts"][1]["boss"] = None
        self.assertEqual(f(o), [0, 0])
        self.assertEqual(f({}), [0, 0])

    def test_omni_tokens_coverage(self):
        """为什么这样屏蔽：标准模式 final_boss 取 acts[2].boss；恐惧模式 final_boss 是第二只首领；第一幕 OMNI 里没有第二幕首领。"""
        from laplace.models.macro_features import omni_tokens
        from tests.test_macro_oracle import make_obs

        std = dict(omni_tokens(_with_act(make_obs(floor=4), 1, second=False)))
        self.assertEqual(std["final_boss"], "ENC:" + ACT3_BOSS)
        dr = omni_tokens(_with_act(make_obs(floor=4), 1))
        self.assertEqual(dict(dr)["final_boss"], "ENC:" + ACT3_SECOND)
        boss_dom = {"act_boss", "final_boss", "dominion_next", "dominion_final"}
        seen = {k for st, k in dr if st in boss_dom}
        self.assertNotIn("ENC:" + ACT2_BOSS, seen)
        self.assertNotIn("ENC:" + ACT3_BOSS, seen)

    def test_encode_and_collate(self):
        from laplace.data.policy_dataset import decision_view
        from laplace.models.macro_features import CardTable, collate_states_np, omni_slot_ids
        from laplace.models.policy_features import encode_policy_step
        from tests.test_macro_policy import _legal, _obs

        env, v = self.env, self.env.vocab
        b2, b3 = v.entity("ENC", ACT2_BOSS), v.entity("ENC", ACT3_BOSS)
        o = _with_act(_obs(), 1)
        (keys, fields, _), _ = decision_view("card_reward", o["screen"], _legal(3))
        table = CardTable()
        st2, a2 = encode_policy_step(o, fields, None, env.cat, v, table, env.scat, env.scat, ver=2)
        st3, a3 = encode_policy_step(o, fields, None, env.cat, v, table, env.scat, env.scat, ver=3)
        self.assertNotIn("x_ahead", st2)                  # v2 编码不带
        self.assertEqual(list(st3["x_ahead"]), [b2, b3])
        for x, y in zip(a2, a3):                          # 候选动作的特征 v2 / v3 逐项相同
            self.assertEqual(set(x), set(y))
            for k in x:
                self.assertTrue(np.array_equal(np.asarray(x[k]), np.asarray(y[k])), k)
        ctab = table.arrays(env.cat, v)
        b = collate_states_np([st3, st2], ctab, omni_ids=omni_slot_ids(v, OMNI_V3))
        self.assertEqual(b["x_ahead"].tolist(), [[b2, b3], [0, 0]])
        b0 = collate_states_np([st3], ctab, omni_ids=set())   # 全知消融
        self.assertEqual(b0["x_ahead"].tolist(), [[0, 0]])


@unittest.skipUnless(HAVE_TORCH, "需要 numpy + torch")
class UpgradeV3Test(unittest.TestCase):
    """小模型：v1 检查点 → v2（boss_dom_elite，v2 支路给非零值模拟训练过）→ v3；另测 v1 → v3 直升。"""

    @classmethod
    def setUpClass(cls):
        from laplace.models.macro_policy import extend_dominion
        from laplace.rl.ppo_pilot import DOMINIONS, load_ckpt, save_ckpt, upgrade_ckpt
        from tests.test_macro_oracle import make_obs
        from tests.test_macro_policy import _Env, _legal, _obs
        from tests.test_policy_inputs2 import _event_legal, _event_obs, _map_legal, _map_obs
        from tests.test_ppo_pilot import _dread_obs

        warnings.simplefilter("ignore")
        cls.env = env = _Env(False)
        torch.manual_seed(3)
        with torch.no_grad():
            for p in env.model.parameters():
                p.add_(0.05 * torch.randn_like(p))
        extend_dominion(env.model, env.vocab, DOMINIONS)
        env.model.add_value_head()
        with torch.no_grad():
            env.model.v2.weight.normal_(0, 0.1)
        cls.td = tempfile.mkdtemp()
        cls.v1 = os.path.join(cls.td, "v1")
        cls.v2 = os.path.join(cls.td, "v2")
        cls.v3 = os.path.join(cls.td, "v3")
        cls.v13 = os.path.join(cls.td, "v1to3")
        opt = torch.optim.AdamW([p for p in env.model.parameters() if p.requires_grad], lr=1e-3)
        sum(p.sum() for p in env.model.parameters()).backward()
        opt.step()
        opt.zero_grad()
        save_ckpt(cls.v1, env.model, env.vocab, {}, {"omni": "boss_dom"}, opt)
        upgrade_ckpt(cls.v1, cls.v2)                       # 缺省 omni = boss_dom_elite（v2）
        # v2 支路给非零值、再走一步优化器（模拟按 v2 训练过若干轮）
        m2, voc2, cv2, ex2 = load_ckpt(cls.v2)
        with torch.no_grad():
            for n in ("a_optkey.weight", "ev_proj.weight", "a_proj2.weight", "elite_proj.weight"):
                dict(m2.named_parameters())[n].normal_(0, 0.05)
        opt2 = torch.optim.AdamW([p for p in m2.parameters() if p.requires_grad], lr=1e-3)
        opt2.load_state_dict(torch.load(os.path.join(cls.v2, "optim.pt")))
        sum(p.sum() for p in m2.parameters()).backward()
        opt2.step()
        save_ckpt(cls.v2, m2, voc2, cv2, ex2, opt2)
        cls.rep = upgrade_ckpt(cls.v2, cls.v3, OMNI_V3)
        cls.rep13 = upgrade_ckpt(cls.v1, cls.v13, OMNI_V3)
        base = make_obs(floor=4)
        cls.cases = []
        for act, second in ((1, True), (2, True), (3, True), (1, False)):
            f = lambda o, act=act, second=second: _with_act(_dread_obs(o), act, second)
            cls.cases += [(f(_obs()), "card_reward", _legal(3)), (f(_event_obs(base)), "event", _event_legal()),
                          (f(_map_obs(base)), "map", _map_legal())]

    @staticmethod
    def _fwd(model, vocab, ver, omni, case):
        from tests.test_policy_inputs2 import UpgradeTest

        UpgradeTest.env = UpgradeV3Test.env
        return UpgradeTest._fwd(model, vocab, ver, omni, case)

    def _load(self, d):
        from laplace.rl.ppo_pilot import load_ckpt

        return load_ckpt(d)

    def test_report(self):
        self.assertEqual((self.rep["feat_ver_before"], self.rep["feat_ver"], self.rep["added"]), (2, 3, ["ahead_side"]))
        self.assertEqual(self.rep["params_new"] - self.rep["params_old"], 1)
        self.assertEqual(self.rep13["added"], ["inputs2", "elite_side", "ahead_side"])
        _, _, _, e3 = self._load(self.v3)
        self.assertEqual((e3["feat_ver"], e3["omni"], e3["omni_before"]), (3, OMNI_V3, "boss_dom_elite"))

    def test_strict_invariance_v2_to_v3(self):
        m2, v2, _, _ = self._load(self.v2)
        m3, v3, _, _ = self._load(self.v3)
        self.assertEqual(v2.tables, v3.tables)            # v2 → v3 词表不动
        for c in self.cases:
            with torch.no_grad():
                a = self._fwd(m2, v2, 2, "boss_dom_elite", c)
                b = self._fwd(m3, v3, 3, OMNI_V3, c)
            self.assertTrue(torch.equal(a["logp"], b["logp"]), c[1])
            self.assertTrue(torch.equal(a["value"], b["value"]), c[1])

    def test_strict_invariance_v1_to_v3(self):
        m1, v1, _, _ = self._load(self.v1)
        m3, v3, _, _ = self._load(self.v13)
        for c in self.cases:
            with torch.no_grad():
                a = self._fwd(m1, v1, 1, "boss_dom", c)
                b = self._fwd(m3, v3, 3, OMNI_V3, c)
            self.assertTrue(torch.equal(a["logp"], b["logp"]), c[1])
            self.assertTrue(torch.equal(a["value"], b["value"]), c[1])

    def test_npz_parity_v3_and_v2(self):
        from laplace.data.policy_dataset import decision_view
        from laplace.models.policy_np import load_policy

        for d, ver, omni in ((self.v3, 3, OMNI_V3), (self.v2, 2, "boss_dom_elite")):
            m, v, _, _ = self._load(d)
            sc = load_policy(os.path.join(d, "policy"), catalog=self.env.raw)
            self.assertEqual(sc.model.feat_ver, ver)
            for c in self.cases:
                obs, screen, legal = c
                (keys, fields, _), _ = decision_view(screen, obs.get("screen") or {}, legal)
                with torch.no_grad():
                    lp = self._fwd(m, v, ver, omni, c)["logp"][0, :len(keys)].numpy()
                p = sc(obs, screen, keys, fields, tel=[0.1] * 8)
                self.assertLess(float(np.abs(np.log(p) - lp).max()), 1e-5, (d, screen))

    def test_v2_passthrough(self):
        """v2 检查点不升级：pcfg / json 不写 ahead_side、feat_ver 仍是 2、模型没有 ahead_proj。"""
        meta = json.load(open(os.path.join(self.v2, "policy.json")))
        self.assertEqual(meta["feat_ver"], 2)
        self.assertNotIn("ahead_side", meta["pcfg"])
        ck = torch.load(os.path.join(self.v2, "policy.pt"), weights_only=False)
        self.assertNotIn("ahead_side", ck["pcfg"])
        m2, _, _, _ = self._load(self.v2)
        self.assertFalse(hasattr(m2, "ahead_proj"))
        self.assertTrue(json.load(open(os.path.join(self.v3, "policy.json")))["pcfg"]["ahead_side"])

    def test_new_param_learns_and_roundtrips(self):
        """ahead_proj 有梯度（只在有非空槽位的步上非零）；更新后输出变；存了再读逐位相同，npz 也跟上。"""
        from laplace.data.policy_dataset import decision_view
        from laplace.models.policy_np import load_policy
        from laplace.rl.ppo_pilot import save_ckpt

        m3, v3, cv, ex = self._load(self.v3)
        m3.train()
        P = dict(m3.named_parameters())
        grads = []
        for c in self.cases:
            m3.zero_grad()
            o = self._fwd(m3, v3, 3, OMNI_V3, c)
            (-o["logp"][0, 1] + o["value"].pow(2).sum()).backward()
            grads.append(float(P["ahead_proj.weight"].grad.abs().sum()))
        # cases（各 3 个界面）：恐惧第 1 幕、恐惧第 2 幕、恐惧第 3 幕、标准第 1 幕。只有恐惧第 3 幕两槽全空 → 梯度严格为 0
        self.assertTrue(all(g > 0 for g in grads[:6] + grads[9:]), grads)
        self.assertTrue(all(g == 0 for g in grads[6:9]), grads)
        # 分槽位：权重左半（槽 0）只在第 1 幕有梯度
        d = self.env.model.ocfg.d_model
        m3.zero_grad()
        o = self._fwd(m3, v3, 3, OMNI_V3, self.cases[3])                # 恐惧第 2 幕：槽 0 空
        (-o["logp"][0, 1]).backward()
        g = P["ahead_proj.weight"].grad
        self.assertEqual(float(g[:, :d].abs().sum()), 0.0)
        self.assertGreater(float(g[:, d:].abs().sum()), 0.0)
        opt = torch.optim.AdamW([p for p in m3.parameters() if p.requires_grad], lr=1e-2)
        opt.load_state_dict(torch.load(os.path.join(self.v3, "optim.pt")))
        m3.zero_grad()
        loss = sum(-self._fwd(m3, v3, 3, OMNI_V3, c)["logp"][0, 1] for c in self.cases)
        loss.backward()
        opt.step()
        self.assertGreater(float(P["ahead_proj.weight"].abs().sum()), 0.0)
        out = os.path.join(self.td, "v3-trained")
        save_ckpt(out, m3, v3, cv, ex, opt)
        m4, v4, _, _ = self._load(out)
        m3.eval()
        sc = load_policy(os.path.join(out, "policy"), catalog=self.env.raw)
        for c in self.cases:
            with torch.no_grad():
                a = self._fwd(m3, v3, 3, OMNI_V3, c)
                b = self._fwd(m4, v4, 3, OMNI_V3, c)
            self.assertTrue(torch.equal(a["logp"], b["logp"]))
            obs, screen, legal = c
            (keys, fields, _), _ = decision_view(screen, obs.get("screen") or {}, legal)
            p = sc(obs, screen, keys, fields, tel=[0.1] * 8)
            self.assertLess(float(np.abs(np.log(p) - a["logp"][0, :len(keys)].numpy()).max()), 1e-5)
        # 训练过的 ahead_proj 只改有非空槽位的步的输出：与同权重但关掉旁路的前向比
        m0 = copy.deepcopy(m4)
        m0.pcfg.ahead_side = False
        with torch.no_grad():
            d = [float((self._fwd(m4, v4, 3, OMNI_V3, c)["logp"] - self._fwd(m0, v4, 3, OMNI_V3, c)["logp"]).abs().max())
                 for c in self.cases]
        self.assertTrue(all(x > 0 for x in d[:6] + d[9:]) and all(x == 0 for x in d[6:9]), d)

    def test_optimizer_expanded(self):
        m3, _, _, _ = self._load(self.v3)
        params = [p for p in m3.parameters() if p.requires_grad]
        sd = torch.load(os.path.join(self.v3, "optim.pt"))
        old = torch.load(os.path.join(self.v2, "optim.pt"))
        n_old = len(old["param_groups"][0]["params"])
        self.assertEqual(len(params) - n_old, 1)
        names = [n for n, p in m3.named_parameters() if p.requires_grad]
        self.assertEqual(names[n_old:], ["ahead_proj.weight"])
        for i, st in old["state"].items():
            self.assertTrue(torch.equal(sd["state"][i]["exp_avg"], st["exp_avg"]))
            self.assertTrue(torch.equal(sd["state"][i]["exp_avg_sq"], st["exp_avg_sq"]))
        opt = torch.optim.AdamW(params, lr=1e-4)
        opt.load_state_dict(sd)
        sum(p.sum() for p in params).backward()
        opt.step()

    def test_upgrade_again_refused_and_old_torch_rejects(self):
        from laplace.models.macro_oracle import MacroConfig
        from laplace.models.macro_policy import MacroPolicyNet, PolicyConfig
        from laplace.rl.ppo_pilot import upgrade_ckpt

        with self.assertRaises(SystemExit):
            upgrade_ckpt(self.v3, os.path.join(self.td, "again"), OMNI_V3)
        with self.assertRaises(SystemExit):             # v2 → v2（同一 omni）也不用升
            upgrade_ckpt(self.v2, os.path.join(self.td, "again2"))
        ck = torch.load(os.path.join(self.v3, "policy.pt"), weights_only=False)
        p = {k: v for k, v in ck["pcfg"].items() if k != "ahead_side"}
        with self.assertRaises(RuntimeError):           # 不认识 ahead_side 的结构读 v3 权重：state_dict 多出键，加载失败
            MacroPolicyNet(MacroConfig(**ck["ocfg"]), PolicyConfig(**p)).load_state_dict(ck["state"])

    def test_npz_rejects_newer_feat_ver(self):
        from laplace.models.policy_np import load_policy

        d = os.path.join(self.td, "future")
        shutil.copytree(self.v3, d)
        mp = os.path.join(d, "policy.json")
        meta = json.load(open(mp))
        meta["feat_ver"] = 99
        json.dump(meta, open(mp, "w"))
        with self.assertRaises(ValueError):
            load_policy(os.path.join(d, "policy"), catalog=self.env.raw)

    def test_run_dir_inplace(self):
        from laplace.rl.ppo_pilot import cmd_upgrade

        rd = os.path.join(self.td, "run")
        shutil.copytree(self.v2, os.path.join(rd, "ckpt", "r029"))
        json.dump({"next_round": 29, "ckpt": "ckpt/r029"}, open(os.path.join(rd, "state.json"), "w"))
        cmd_upgrade(argparse.Namespace(run_dir=rd, src=None, out=None, omni=OMNI_V3, option_keys=None))
        st = json.load(open(os.path.join(rd, "state.json")))
        self.assertEqual((st["ckpt"], st["next_round"]), ("ckpt/r029-v3", 29))
        self.assertTrue(os.path.exists(os.path.join(rd, "state.json.bak-v2")))
        self.assertEqual(json.load(open(os.path.join(rd, "ckpt", "r029-v3", "policy.json")))["feat_ver"], 3)

    def test_ablate_act3b_arm(self):
        from laplace.rl.ablate_inputs2 import ablate

        out = os.path.join(self.td, "abl3")
        rep = ablate(self.v3, out)
        self.assertIn("zero_ahead", rep["variants"])
        self.assertEqual([x["name"] for x in rep["variants"]["zero_ahead"]["zeroed"]], ["ahead_proj.weight"])
        self.assertIn("ahead_proj.weight", [x["name"] for x in rep["variants"]["zero_all"]["zeroed"]])
        self.assertEqual(rep["uncovered_v2_params"], [])
        self.assertTrue(all(v["verify"]["ok"] for v in rep["variants"].values()))
        rep1 = ablate(self.v3, os.path.join(self.td, "abl3only"), only=["zero_ahead"])
        self.assertEqual(list(rep1["variants"]), ["zero_ahead"])
        rep2 = ablate(self.v2, os.path.join(self.td, "abl2"))          # v2 检查点：这一臂自动跳过，其余四臂照旧
        self.assertEqual(sorted(rep2["variants"]), ["zero_all", "zero_elite", "zero_event", "zero_map"])
        self.assertIn("zero_ahead", rep2["skipped_variants"])
        self.assertNotIn("ahead_proj.weight", [x["name"] for x in rep2["variants"]["zero_all"]["zeroed"]])


if __name__ == "__main__":
    unittest.main()
