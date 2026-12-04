"""策略输入 v2（事件选项内容、地图下游走法、精英旁路）的定向测试：
地图量的定义（手搓小图）、事件选项键的解析、旧检查点 → v2 升级前后输出严格相同（torch 与 npz）、新支路梯度非零且一步更新后输出会变、
旧检查点直通（v1 编码不带 v2 字段、导出不写 feat_ver）、优化器状态扩张。

python -m unittest tests.test_policy_inputs2（缺 torch 时只跑地图量与选项键）。
"""
import copy
import json
import os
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


def _node(c, r, t, ch=()):
    return {"col": c, "row": r, "type": t, "children": [f"{a},{b}" for a, b in ch]}


def _map_a():
    """行 0：A(0,0) Monster → (0,1) Elite、(1,1) Monster；B(2,0) Monster → (1,1)、(2,1) Elite
    行 1：(0,1) Elite → (0,2) RestSite；(1,1) Monster → (0,2)、(1,2) Shop；(2,1) Elite → (1,2)
    行 2：(0,2) RestSite → (0,3) Elite；(1,2) Shop → (0,3)、(1,3) Monster
    行 3（首领前最后一行）：(0,3) Elite → 首领；(1,3) Monster → 首领
    行 4：(0,4) Boss"""
    return {"nodes": [
        _node(0, 0, "Monster", [(0, 1), (1, 1)]), _node(2, 0, "Monster", [(1, 1), (2, 1)]),
        _node(0, 1, "Elite", [(0, 2)]), _node(1, 1, "Monster", [(0, 2), (1, 2)]), _node(2, 1, "Elite", [(1, 2)]),
        _node(0, 2, "RestSite", [(0, 3)]), _node(1, 2, "Shop", [(0, 3), (1, 3)]),
        _node(0, 3, "Elite", [(0, 4)]), _node(1, 3, "Monster", [(0, 4)]),
        _node(0, 4, "Boss"),
    ], "current": None, "boss": "0,4"}


@unittest.skipUnless(HAVE_NP, "需要 numpy")
class MapPathsTest(unittest.TestCase):
    def test_hand_map(self):
        from laplace.models.macro_features import F_MAP_PATH, MAP_PATH_NAMES, map_paths

        self.assertEqual(len(MAP_PATH_NAMES), F_MAP_PATH)
        m = _map_a()
        f = dict(zip(MAP_PATH_NAMES, map_paths(m, 0, 0)))
        # A(0,0)：下一行 Elite + Monster → 不是全精英、无火堆、无商店
        self.assertEqual((f["next_all_elite"], f["next_any_rest"], f["next_any_shop"]), (0.0, 0.0, 0.0))
        self.assertEqual(f["rest_reachable"], 1.0)
        # 到最近火堆最少战斗：A(怪) → (0,1)精英 / (1,1)怪 → (0,2)火堆：2 场
        self.assertAlmostEqual(f["fights_to_rest"], 2 / 3)
        # 最少精英走法到火堆：A → (1,1) → (0,2)：0 只
        self.assertAlmostEqual(f["elites_to_rest"], 0.0)
        # 到首领：最少精英 A→(1,1)→(1,2)→(1,3)→首领 = 0；最多 A→(0,1)E→(0,2)→(0,3)E = 2
        self.assertAlmostEqual(f["min_elites_boss"], 0.0)
        self.assertAlmostEqual(f["max_elites_boss"], 2 / 3)
        self.assertAlmostEqual(f["max_rests_boss"], 1 / 3)
        self.assertAlmostEqual(f["max_shops_boss"], 1 / 2)
        self.assertEqual(f["last_row_rest"], 0.0)            # 行 3 没有火堆
        # B(2,0)：下一行 (1,1) 怪、(2,1) 精英；B → (2,1)E → (1,2)商店 → (0,3)E：最多 2 精英；火堆只能经 (1,1)→(0,2)
        g = dict(zip(MAP_PATH_NAMES, map_paths(m, 2, 0)))
        self.assertAlmostEqual(g["fights_to_rest"], 2 / 3)
        self.assertAlmostEqual(g["max_rests_boss"], 1 / 3)
        self.assertAlmostEqual(g["max_elites_boss"], 2 / 3)
        # (2,1) 精英：下一行只有商店；之后到不了火堆 → 到不了的上限 2.0
        h = dict(zip(MAP_PATH_NAMES, map_paths(m, 2, 1)))
        self.assertEqual((h["next_all_elite"], h["next_any_shop"], h["rest_reachable"]), (0.0, 1.0, 0.0))
        self.assertEqual((h["fights_to_rest"], h["elites_to_rest"]), (2.0, 2.0))
        self.assertAlmostEqual(h["min_elites_boss"], 1 / 3)  # 它自己就是精英
        # (0,1) 精英：下一行只有火堆 → next_any_rest = 1；火堆前必打 1 只（它自己）
        e = dict(zip(MAP_PATH_NAMES, map_paths(m, 0, 1)))
        self.assertEqual(e["next_any_rest"], 1.0)
        self.assertAlmostEqual(e["elites_to_rest"], 0.5)
        self.assertAlmostEqual(e["fights_to_rest"], 1 / 3)
        # (0,2) 火堆本身：到火堆 0 场；下一行全是精英
        r = dict(zip(MAP_PATH_NAMES, map_paths(m, 0, 2)))
        self.assertEqual((r["rest_reachable"], r["fights_to_rest"], r["next_all_elite"]), (1.0, 0.0, 1.0))

    def test_last_row_and_edges(self):
        from laplace.models.macro_features import F_MAP_PATH, MAP_PATH_NAMES, map_paths

        m = _map_a()
        m["nodes"][7]["type"] = "RestSite"                    # (0,3) 改成火堆：首领前最后一行有火堆
        f = dict(zip(MAP_PATH_NAMES, map_paths(m, 0, 0)))
        self.assertEqual(f["last_row_rest"], 1.0)
        g = dict(zip(MAP_PATH_NAMES, map_paths(m, 1, 3)))      # 已在最后一行、自己不是火堆
        self.assertEqual((g["last_row_rest"], g["rest_reachable"]), (0.0, 0.0))
        self.assertEqual(g["next_any_rest"], 0.0)              # 下一行是首领
        g2 = dict(zip(MAP_PATH_NAMES, map_paths(m, 0, 3)))     # 已在最后一行、自己是火堆
        self.assertEqual((g2["last_row_rest"], g2["fights_to_rest"]), (1.0, 0.0))
        b = dict(zip(MAP_PATH_NAMES, map_paths(m, 0, 4)))      # 首领格：没有下一行
        self.assertEqual((b["next_all_elite"], b["last_row_rest"], b["min_elites_boss"]), (0.0, 0.0, 0.0))
        self.assertEqual(map_paths(m, 9, 9), [0.0] * F_MAP_PATH)   # 不在图里
        self.assertEqual(map_paths({}, 0, 0), [0.0] * F_MAP_PATH)
        self.assertEqual(map_paths(m, None, None), [0.0] * F_MAP_PATH)

    def test_dead_end_branch_ignored_for_boss_counts(self):
        """到不了首领的支路不进「到首领」的最多 / 最少计数。"""
        from laplace.models.macro_features import MAP_PATH_NAMES, map_paths

        m = {"nodes": [_node(0, 0, "Monster", [(0, 1), (1, 1)]), _node(0, 1, "Elite", []), _node(1, 1, "Monster", [(0, 2)]),
                       _node(0, 2, "Boss")]}
        f = dict(zip(MAP_PATH_NAMES, map_paths(m, 0, 0)))
        self.assertEqual(f["max_elites_boss"], 0.0)

    def test_clipping(self):
        from laplace.models.macro_features import MAP_PATH_NAMES, map_paths

        # 一条 10 格的精英链 → 首领：计数裁剪到上限
        nodes = [_node(0, r, "Elite", [(0, r + 1)]) for r in range(10)] + [_node(0, 10, "Boss")]
        f = dict(zip(MAP_PATH_NAMES, map_paths({"nodes": nodes}, 0, 0)))
        self.assertEqual((f["min_elites_boss"], f["max_elites_boss"], f["fights_to_rest"], f["elites_to_rest"]), (2.0, 2.0, 2.0, 2.0))


class _V:
    """最小词表替身：只用到 index。"""

    def __init__(self, ent, events):
        self.index = {"entity": {k: i for i, k in enumerate(["<PAD>", "<UNK>"] + ent)},
                      "a_event": {k: i for i, k in enumerate(["<PAD>", "<UNK>"] + events)}}


@unittest.skipUnless(HAVE_NP, "需要 numpy")
class OptionKeyTest(unittest.TestCase):
    def test_parse(self):
        from laplace.models.policy_features import option_entity, option_key, option_tail

        self.assertEqual(option_key("NEOW", "NEOW.pages.INITIAL.options.WINGED_BOOTS"), "NEOW.pages.INITIAL.options.WINGED_BOOTS")
        self.assertEqual(option_key("THE_ARCHITECT", "PROCEED"), "THE_ARCHITECT.PROCEED")
        self.assertEqual(option_key("THE_ARCHITECT", "THE_ARCHITECT.dialogue.0"), "THE_ARCHITECT.dialogue.0")
        self.assertIsNone(option_key("NEOW", None))
        self.assertEqual(option_tail("ENDLESS_CONVEYOR.pages.ALL.options.CLAM_ROLL"), "CLAM_ROLL")
        self.assertEqual(option_tail("THE_ARCHITECT.dialogue.0"), "0")
        v = _V(["RELIC:GOLDEN_COMPASS", "CARD:LIFT", "POT:FIRE_POTION", "CARD:SHIV"], ["STONE_OF_ALL_TIME", "TRIAL"])
        self.assertEqual(option_entity("TEZCATARA", "TEZCATARA.pages.INITIAL.options.GOLDEN_COMPASS", v), ("RELIC", "GOLDEN_COMPASS"))
        self.assertEqual(option_entity("X", "X.pages.INITIAL.options.FIRE_POTION", v), ("POT", "FIRE_POTION"))
        # 普通事件（在 a_event 表里）的选项名撞上牌名不认；先古之民类（不在表里）才认牌
        self.assertIsNone(option_entity("STONE_OF_ALL_TIME", "STONE_OF_ALL_TIME.pages.INITIAL.options.LIFT", v))
        self.assertEqual(option_entity("NEOW", "NEOW.pages.INITIAL.options.SHIV", v), ("CARD", "SHIV"))
        self.assertIsNone(option_entity("TRIAL", "TRIAL.pages.MERCHANT.options.GUILTY", v))

    def test_key_file_deterministic(self):
        from laplace.models.policy_features import load_option_keys

        a, b = load_option_keys(), load_option_keys()
        self.assertEqual(a, b)
        self.assertEqual(a, sorted(set(a)))
        self.assertIn("NEOW.pages.INITIAL.options.WINGED_BOOTS", a)
        self.assertIn("ENDLESS_CONVEYOR.pages.GRAB_SOMETHING_OFF_THE_BELT.options.LEAVE", a)
        self.assertFalse(any("<" in k or "/" in k for k in a))


def _event_obs(base):
    o = copy.deepcopy(base)
    o["screenKind"] = "event"
    o["screen"] = {"kind": "event", "event": "NEOW", "options": [
        {"index": 0, "textKey": "NEOW.pages.INITIAL.options.LARGE_CAPSULE"},
        {"index": 1, "textKey": "NEOW.pages.INITIAL.options.NEW_LEAF"},
        {"index": 2, "textKey": "NEOW.pages.INITIAL.options.CHAOS"}]}
    return o


def _event_legal():
    return [{"kind": "event", "event": "NEOW", "option": i, "textKey": t, "key": f"event:{i}:{t}"} for i, t in
            enumerate(["NEOW.pages.INITIAL.options.LARGE_CAPSULE", "NEOW.pages.INITIAL.options.NEW_LEAF",
                       "NEOW.pages.INITIAL.options.CHAOS"])]


def _map_obs(base):
    o = copy.deepcopy(base)
    o["screenKind"] = "map"
    o["screen"] = {"kind": "map"}
    o["map"] = _map_a()
    o["map"]["nodes"][1]["children"] = ["2,1"]       # B 只通精英 (2,1)：与 A 同房型、旧 5 维摘要不同、下游走法也不同
    return o


def _map_legal():
    return [{"kind": "map", "col": c, "row": 0, "pointType": "Monster", "key": f"map:{c},0"} for c in (0, 2)]


@unittest.skipUnless(HAVE_TORCH, "需要 numpy + torch")
class UpgradeTest(unittest.TestCase):
    """小模型：旧格式检查点（价值头、boss_dom）→ upgrade_ckpt → v2；三类界面（卡牌奖励、事件、选路）× 标准 / 恐惧观测。"""

    @classmethod
    def setUpClass(cls):
        from laplace.rl.ppo_pilot import DOMINIONS, save_ckpt, upgrade_ckpt
        from laplace.models.macro_policy import extend_dominion
        from tests.test_macro_policy import _Env
        from tests.test_ppo_pilot import _dread_obs

        warnings.simplefilter("ignore")
        cls.env = env = _Env(False)
        torch.manual_seed(1)
        with torch.no_grad():
            for p in env.model.parameters():
                p.add_(0.05 * torch.randn_like(p))
        extend_dominion(env.model, env.vocab, DOMINIONS)
        env.model.add_value_head()
        with torch.no_grad():                     # 价值头也给非零值（模拟训练过的）
            env.model.v2.weight.normal_(0, 0.1)
        cls.td = tempfile.mkdtemp()
        cls.old = os.path.join(cls.td, "old")
        cls.new = os.path.join(cls.td, "new")
        opt = torch.optim.AdamW([p for p in env.model.parameters() if p.requires_grad], lr=1e-3)
        cls.cases = cls._cases(env, _dread_obs)
        # 一步更新，让优化器有状态
        loss = sum(cls._fwd(env.model, env.vocab, 1, "boss_dom", c)["logp"][0, 0] for c in cls.cases[:2])
        loss.backward()
        opt.step()
        opt.zero_grad()
        save_ckpt(cls.old, env.model, env.vocab, {}, {"omni": "boss_dom"}, opt)
        cls.rep = upgrade_ckpt(cls.old, cls.new)

    @classmethod
    def _cases(cls, env, dread):
        from tests.test_macro_policy import _legal, _obs
        from tests.test_macro_oracle import make_obs

        base = make_obs(floor=4)
        out = []
        for f in (lambda o: o, dread):
            out += [(f(_obs()), "card_reward", _legal(3)), (f(_event_obs(base)), "event", _event_legal()),
                    (f(_map_obs(base)), "map", _map_legal())]
        return out

    @staticmethod
    def _fwd(model, vocab, ver, omni, case, table=None):
        from laplace.data.policy_dataset import decision_view
        from laplace.models.macro_features import CardTable, omni_slot_ids
        from laplace.models.policy_features import encode_policy_step
        from laplace.train.train_macro_policy import batch_of

        env = UpgradeTest.env
        obs, screen, legal = case
        (keys, fields, _), _ = decision_view(screen, obs.get("screen") or {}, legal)
        table = table or CardTable()
        st, acts = encode_policy_step(obs, fields, [0.1] * 8, env.cat, vocab, table, env.scat, env.scat, ver=ver)
        it = {"state": st, "actions": acts, "chosen": 0}
        return model(batch_of([it], table.arrays(env.cat, vocab), omni_slot_ids(vocab, omni), "cpu"))

    def _load(self, d):
        from laplace.rl.ppo_pilot import load_ckpt

        return load_ckpt(d)

    def test_strict_invariance(self):
        m0, v0, _, e0 = self._load(self.old)
        m1, v1, _, e1 = self._load(self.new)
        self.assertEqual((e1["feat_ver"], e1["omni"]), (2, "boss_dom_elite"))
        self.assertNotIn("feat_ver", e0)
        for c in self.cases:
            with torch.no_grad():
                a = self._fwd(m0, v0, 1, "boss_dom", c)
                b = self._fwd(m1, v1, 2, "boss_dom_elite", c)
            self.assertTrue(torch.equal(a["logp"], b["logp"]), c[1])
            self.assertTrue(torch.equal(a["value"], b["value"]), c[1])

    def test_v2_inputs_present(self):
        """v2 编码确实带上了新输入（否则「不变」是空话）。"""
        from laplace.data.policy_dataset import decision_view
        from laplace.models.macro_features import CardTable
        from laplace.models.policy_features import encode_policy_step

        m1, v1, _, _ = self._load(self.new)
        ev = self.cases[4]                                   # 恐惧模式事件
        (k, fields, _), _ = decision_view("event", ev[0]["screen"], ev[2])
        st, acts = encode_policy_step(ev[0], fields, None, self.env.cat, v1, CardTable(), self.env.scat, self.env.scat, ver=2)
        self.assertEqual(acts[0]["a_xent"], v1.entity("RELIC", "LARGE_CAPSULE"))
        self.assertEqual(acts[1]["a_xent"], 0)
        self.assertEqual(acts[2]["a_xent"], v1.entity("CARD", "CHAOS"))   # NEOW 不在事件表 → 认牌
        self.assertGreater(acts[2]["a_xctok"], 0)
        self.assertGreater(acts[1]["a_optkey"], 1)           # NEW_LEAF 在选项键表里
        self.assertEqual(acts[2]["a_optkey"], 1)             # 表里没有 → UNK
        self.assertEqual(list(st["x_elite"]), [v1.entity("ENC", "KNIGHTS_ELITE"), v1.entity("ENC", "INFESTED_PRISMS_ELITE")])
        mp = self.cases[5]
        (k, fields, _), _ = decision_view("map", mp[0]["screen"], mp[2])
        _, acts = encode_policy_step(mp[0], fields, None, self.env.cat, v1, CardTable(), self.env.scat, self.env.scat, ver=2)
        self.assertGreater(float(np.abs(acts[0]["a_cont2"] - acts[1]["a_cont2"]).sum()), 0.0)

    def test_new_params_learn(self):
        """新支路不是死参数：梯度非零，一步更新后输出变了。"""
        m1, v1, _, _ = self._load(self.new)
        m1.train()
        loss = 0
        for c in self.cases:
            o = self._fwd(m1, v1, 2, "boss_dom_elite", c)
            loss = loss - o["logp"][0, 1] + o["value"].pow(2).sum()
        loss.backward()
        for n in ("a_optkey.weight", "ev_proj.weight", "a_proj2.weight", "elite_proj.weight"):
            self.assertGreater(float(dict(m1.named_parameters())[n].grad.abs().sum()), 0.0, n)
        with torch.no_grad():
            before = [self._fwd(m1.eval(), v1, 2, "boss_dom_elite", c)["logp"].clone() for c in self.cases]
            for n in ("a_optkey.weight", "ev_proj.weight", "a_proj2.weight", "elite_proj.weight"):
                p = dict(m1.named_parameters())[n]
                p -= 0.1 * p.grad
            after = [self._fwd(m1, v1, 2, "boss_dom_elite", c)["logp"] for c in self.cases]
        for c, x, y in zip(self.cases, before, after):      # 每个观测都带精英（旁路），三类界面输出都会变
            self.assertGreater(float((x - y).abs().max()), 0.0, c[1])

    def test_npz_parity_new(self):
        from laplace.data.policy_dataset import decision_view
        from laplace.models.policy_np import load_policy

        m1, v1, _, _ = self._load(self.new)
        sc = load_policy(os.path.join(self.new, "policy"), catalog=self.env.raw)
        self.assertEqual(sc.model.feat_ver, 2)
        for c in self.cases:
            obs, screen, legal = c
            (keys, fields, _), _ = decision_view(screen, obs.get("screen") or {}, legal)
            with torch.no_grad():
                lp = self._fwd(m1, v1, 2, "boss_dom_elite", c)["logp"][0, :len(keys)].numpy()
            p = sc(obs, screen, keys, fields, tel=[0.1] * 8)
            self.assertLess(float(np.abs(np.log(p) - lp).max()), 1e-5, screen)

    def test_npz_value_head(self):
        """policy_np 的只读价值输出与 torch 价值头一致；probs_value 的概率与 __call__ 逐位相同。"""
        from laplace.data.policy_dataset import decision_view
        from laplace.models.policy_np import load_policy

        m1, v1, _, _ = self._load(self.new)
        sc = load_policy(os.path.join(self.new, "policy"), catalog=self.env.raw)
        for c in self.cases:
            obs, screen, legal = c
            (keys, fields, _), _ = decision_view(screen, obs.get("screen") or {}, legal)
            with torch.no_grad():
                tv = float(self._fwd(m1, v1, 2, "boss_dom_elite", c)["value"][0])
            p, v = sc.probs_value(obs, screen, keys, fields, tel=[0.1] * 8)
            self.assertEqual(p, sc(obs, screen, keys, fields, tel=[0.1] * 8), screen)
            self.assertLess(abs(v - tv), 1e-5, screen)
            self.assertNotEqual(v, 0.0)

    def test_old_passthrough(self):
        """旧检查点不升级：导出 json 不写 feat_ver、v1 编码不带 v2 字段、npz 推理按 v1 走且与 torch 一致。"""
        from laplace.data.policy_dataset import decision_view
        from laplace.models.macro_features import CardTable
        from laplace.models.policy_features import encode_policy_step
        from laplace.models.policy_np import load_policy

        meta = json.load(open(os.path.join(self.old, "policy.json")))
        self.assertNotIn("feat_ver", meta)
        self.assertFalse(set(meta["pcfg"]) & {"n_a_optkey", "f_acont2", "ev_ent", "elite_side"})   # 旧格式不写 v2 字段
        sc = load_policy(os.path.join(self.old, "policy"), catalog=self.env.raw)
        self.assertEqual(sc.model.feat_ver, 1)
        m0, v0, _, _ = self._load(self.old)
        self.assertFalse(m0.pcfg.ev_ent or m0.pcfg.elite_side or m0.pcfg.n_a_optkey)
        for c in self.cases:
            obs, screen, legal = c
            (keys, fields, _), _ = decision_view(screen, obs.get("screen") or {}, legal)
            st, acts = encode_policy_step(obs, fields, None, self.env.cat, v0, CardTable(), self.env.scat, self.env.scat, ver=1)
            self.assertNotIn("x_elite", st)
            self.assertFalse(any("a_cont2" in a or "a_optkey" in a for a in acts))
            with torch.no_grad():
                lp = self._fwd(m0, v0, 1, "boss_dom", c)["logp"][0, :len(keys)].numpy()
            p = sc(obs, screen, keys, fields, tel=[0.1] * 8)
            self.assertLess(float(np.abs(np.log(p) - lp).max()), 1e-5, screen)

    def test_optimizer_expanded(self):
        m1, _, _, _ = self._load(self.new)
        params = [p for p in m1.parameters() if p.requires_grad]
        opt = torch.optim.AdamW(params, lr=1e-4)
        sd = torch.load(os.path.join(self.new, "optim.pt"))
        opt.load_state_dict(sd)
        old = torch.load(os.path.join(self.old, "optim.pt"))
        n_old = len(old["param_groups"][0]["params"])
        self.assertEqual(len(sd["param_groups"][0]["params"]), len(params))
        self.assertEqual(len(params) - n_old, 4)             # a_optkey、ev_proj、a_proj2、elite_proj
        for i, st in old["state"].items():                   # 原有参数的动量原样保留
            self.assertTrue(torch.equal(sd["state"][i]["exp_avg"], st["exp_avg"]))
        names = [n for n, p in m1.named_parameters() if p.requires_grad]
        self.assertEqual(names[n_old:], ["a_optkey.weight", "ev_proj.weight", "a_proj2.weight", "elite_proj.weight"])
        # 能接着走一步
        loss = sum(p.sum() for p in params)
        loss.backward()
        opt.step()

    def test_upgrade_twice_refused(self):
        from laplace.rl.ppo_pilot import upgrade_ckpt

        with self.assertRaises(SystemExit):
            upgrade_ckpt(self.new, os.path.join(self.td, "again"))

    def test_run_dir_inplace(self):
        """--run-dir：state.json 改指 <ckpt>-v2，原文件留备份。"""
        import argparse
        import shutil

        from laplace.rl.ppo_pilot import cmd_upgrade

        rd = os.path.join(self.td, "run")
        shutil.copytree(self.old, os.path.join(rd, "ckpt", "r003"))
        json.dump({"next_round": 3, "ckpt": "ckpt/r003"}, open(os.path.join(rd, "state.json"), "w"))
        cmd_upgrade(argparse.Namespace(run_dir=rd, src=None, out=None, omni="boss_dom_elite", option_keys=None))
        st = json.load(open(os.path.join(rd, "state.json")))
        self.assertEqual((st["ckpt"], st["next_round"]), ("ckpt/r003-v2", 3))
        self.assertTrue(os.path.exists(os.path.join(rd, "state.json.bak-v1")))
        self.assertTrue(os.path.exists(os.path.join(rd, "ckpt", "r003-v2", "policy.npz")))


if __name__ == "__main__":
    unittest.main()
