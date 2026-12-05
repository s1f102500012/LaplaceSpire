"""策略输入 v4（外壳预看：选路候选 / 战后奖励 / 事件与休息处选项 / 选牌候选；先古之民选项；牌组结构统计）的定向测试：
- 预看压缩与各特征的取值（合成的外壳返回）；旧步记录没有 peek / 旧观测没有 ancientOptions 时全 0；
- v3 → v4 升级前后输出逐位相同（带预看的步也一样，零初始化）；torch 对 NumPy；各组有梯度、关一组只影响该组有信息的步；
- 分组升级顺序约束、就地升级、优化器状态扩张、v4 置零消融各臂。

python3 -m unittest tests.test_policy_inputs4
"""
import argparse
import copy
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

OMNI_V3, OMNI_V4 = "boss_dom_elite_omni", "boss_dom_elite_omni4"
V4 = ["pk_map", "pk_rew", "pk_ev", "pk_sel", "anc_opt", "deck"]


def _card(cid, up=0, ench=None):
    return {"id": cid, "upgrades": up, "type": "Attack", "rarity": "Common",
            "enchantment": ({"id": ench, "amount": 1} if ench else None), "affliction": None, "growth": None}


def _nodes_result():
    return {"kind": "nodes", "nodes": [
        {"coord": "0,0", "screen": "event", "room": "EventRoom", "roomType": "Event", "event": "TRASH_HEAP"},
        {"coord": "2,0", "screen": "combat", "room": "CombatRoom", "roomType": "Monster", "encounter": "NIBBITS_WEAK",
         "combatRewards": {"rewards": [{"kind": "gold", "amount": 17, "taken": False},
                                       {"kind": "potion", "potion": "FIRE_POTION", "taken": False},
                                       {"kind": "card", "cards": [_card("BASH"), _card("MOLTEN_FIST", 1)], "taken": False}]}},
        {"coord": "3,0", "screen": "shop", "room": "MerchantRoom", "roomType": "Shop",
         "shop": [{"entry": 0, "cost": 150, "stocked": True, "kind": "relic", "relic": "ANCHOR"},
                  {"entry": 1, "cost": 50, "stocked": True, "kind": "card", "card": _card("BASH", 1)},
                  {"entry": 2, "cost": 60, "stocked": False, "kind": "card", "card": _card("MOLTEN_FIST")},
                  {"entry": 3, "cost": 75, "stocked": True, "kind": "card_removal"}]}]}


def _outcome(add=(), rem=(), radd=(), dhp=0, dgold=0):
    return {"dhp": dhp, "dmhp": 0, "dgold": dgold, "mhp": 80, "hp": 70 + dhp, "cardsAdded": list(add), "cardsRemoved": list(rem),
            "relicsAdded": list(radd), "relicsRemoved": [], "potionsAdded": [], "potionsRemoved": []}


def _event_result():
    keys = ["NEOW.pages.INITIAL.options.LARGE_CAPSULE", "NEOW.pages.INITIAL.options.NEW_LEAF", "NEOW.pages.INITIAL.options.CHAOS"]
    return {"kind": "event_options", "options": [
        {"action": f"event:0:{keys[0]}", "screen": "event", "outcome": _outcome(radd=["ANCHOR"], dhp=-5)},
        {"action": f"event:1:{keys[1]}", "screen": "card_select", "outcome": _outcome(),
         "select": {"context": "FromDeckForTransformation", "multi": False, "cands": [
             {"action": "card_select:pick:0:BASH", "screen": "event", "outcome": _outcome([_card("MOLTEN_FIST")], [_card("BASH")])},
             {"action": "card_select:pick:1:DRUM_OF_BATTLE", "screen": "event",
              "outcome": _outcome([_card("BASH", 0, "SHARP")], [_card("DRUM_OF_BATTLE")])}]}},
        {"action": f"event:2:{keys[2]}", "screen": "event", "outcome": _outcome([_card("BASH")], dgold=-20)}]}


def _select_obs(base):
    o = copy.deepcopy(base)
    o["screenKind"] = "card_select"
    o["screen"] = {"kind": "card_select", "context": {"kind": "FromDeckForTransformation"},
                   "options": [_card("BASH"), _card("DRUM_OF_BATTLE"), _card("MOLTEN_FIST", 0, "SHARP")]}
    return o


def _select_legal():
    return [{"kind": "card_select_pick", "index": i, "card": c, "key": f"card_select:pick:{i}:{c}"}
            for i, c in enumerate(["BASH", "DRUM_OF_BATTLE", "MOLTEN_FIST"])]


def _select_result():
    return {"kind": "select_outcomes", "context": "FromDeckForTransformation", "multi": False, "cands": [
        {"action": "card_select:pick:0:BASH", "screen": "event", "outcome": _outcome([_card("MOLTEN_FIST", 1)], [_card("BASH")])},
        {"action": "card_select:pick:2:MOLTEN_FIST", "screen": "event",
         "outcome": _outcome([_card("BASH", 0, "SHARP")], [_card("MOLTEN_FIST", 0, "SHARP")], radd=["ANCHOR"])}]}


def _map_legal3():
    return [{"kind": "map", "col": c, "row": 0, "pointType": t, "key": f"map:{c},0"} for c, t in ((0, "Unknown"), (2, "Monster"), (3, "Shop"))]


def _map_obs3(base):
    from tests.test_policy_inputs2 import _map_obs

    o = _map_obs(base)
    nodes = o["map"]["nodes"]
    if not any(n["col"] == 3 and n["row"] == 0 for n in nodes):
        nodes.append({"col": 3, "row": 0, "type": "Shop", "children": []})
    return o


def _with_ancient_opts(o):
    o = copy.deepcopy(o)
    for ac in o["omniscient"]["acts"]:
        ac["ancientOptions"] = {"event": ac.get("ancient"), "options": [
            {"textKey": f"{ac.get('ancient')}.pages.INITIAL.options.ANCHOR", "relic": "ANCHOR"},
            {"textKey": f"{ac.get('ancient')}.pages.INITIAL.options.NOPE", "relic": None}]}
    return o


@unittest.skipUnless(HAVE_TORCH, "需要 numpy + torch")
class PeekFeaturesTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        from laplace.models.macro_features import ANCIENTS
        from laplace.models.peek_features import PEEK_ROOMS
        from laplace.models.policy_features import CAND_ENCHANTMENTS
        from tests.test_macro_policy import _Env

        warnings.simplefilter("ignore")
        cls.env = _Env(False)
        v = cls.env.vocab = copy.deepcopy(cls.env.vocab)
        for t, lst in (("omni_ancient", ANCIENTS), ("peek_room", PEEK_ROOMS), ("cand_ench", CAND_ENCHANTMENTS),
                       ("a_optkey", ["TEZCATARA.pages.INITIAL.options.ANCHOR"])):
            v.tables[t] = ["<PAD>", "<UNK>"] + list(lst)
            v.index[t] = {x: i for i, x in enumerate(v.tables[t])}

    def test_compact_and_map_reward(self):
        from laplace.models.peek_features import compact_nodes, map_peek, reward_peek
        from tests.test_macro_oracle import make_obs

        v = self.env.vocab
        pk = compact_nodes(_nodes_result())
        self.assertEqual(pk["nodes"]["3,0"]["shop"], [["relic", "ANCHOR", 150, 0], ["card", "BASH", 50, 1], ["card_removal", None, 75, 0]])
        self.assertEqual(pk["nodes"]["2,0"]["rew"], {"cards": [["BASH", 0], ["MOLTEN_FIST", 1]], "n_card": 1, "potions": ["FIRE_POTION"],
                                                     "relics": [], "gold": 17})
        obs = make_obs(floor=4)
        obs["player"]["gold"] = 100
        legal = _map_legal3()
        r0, e0, ent0, c0 = map_peek(pk, legal[0], obs, v)
        self.assertEqual((r0, e0), (v.lookup("peek_room", "Event"), v.lookup("a_event", "TRASH_HEAP")))
        self.assertEqual(list(c0[:2]), [1.0, 1.0])                   # 问号格已知真实房型
        _, _, ent3, c3 = map_peek(pk, legal[2], obs, v)
        self.assertEqual(int(ent3[0]), v.entity("RELIC", "ANCHOR"))
        self.assertEqual(int(ent3[3]), v.entity("CARD", "BASH"))
        self.assertAlmostEqual(float(c3[5]), 2 / 5.0)               # 买得起：牌 50、删牌 75
        _, _, ent2, _ = map_peek(pk, legal[1], obs, v)
        self.assertEqual(int(ent2[-1]), v.entity("ENC", "NIBBITS_WEAK"))
        rw, rc = reward_peek(pk, legal[1], obs, v)
        self.assertEqual([int(x) for x in rw[:3]], [v.entity("CARD", "BASH"), v.entity("CARD", "MOLTEN_FIST"), 0])
        self.assertEqual(list(rc), [1.0, 0.17, 0.5, 0.0])
        pk2 = copy.deepcopy(pk)
        pk2["nodes"]["2,0"]["enc"] = "GREMLIN_MERC_NORMAL"           # 偷钱的遭遇：金币置 0、标志位 1
        self.assertEqual(list(reward_peek(pk2, legal[1], obs, v)[1]), [1.0, 0.0, 0.5, 1.0])
        # 没有预看 / 不是这一格
        self.assertFalse(map_peek(None, legal[0], obs, v)[2].any())
        self.assertFalse(reward_peek(pk, legal[0], obs, v)[1].any())

    def test_event_and_select(self):
        from laplace.models.peek_features import compact_event, compact_select, event_peek, select_peek
        from laplace.models.macro_features import CardTable
        from laplace.models.policy_features import fields_to_action
        from laplace.data.policy_dataset import decision_view
        from tests.test_macro_oracle import make_obs

        v, env = self.env.vocab, self.env
        pe = compact_event(_event_result())
        self.assertEqual(sorted(pe["opts"]), ["0", "1", "2"])
        e0, c0 = event_peek(pe, {"kind": "event", "option": 0}, v, env.scat)
        self.assertEqual(int(e0[8]), v.entity("RELIC", "ANCHOR"))
        self.assertAlmostEqual(float(c0[1]), -5 / 80)
        e1, c1 = event_peek(pe, {"kind": "event", "option": 1}, v, env.scat)
        self.assertEqual(c1[10], 1.0)
        self.assertAlmostEqual(float(c1[11]), 0.2)                   # 2 个候选
        self.assertTrue(int(e1[14]) in (v.entity("CARD", "MOLTEN_FIST"), v.entity("CARD", "BASH")))   # sel_best 段
        self.assertEqual(int(e0[14]), 0)
        multi = copy.deepcopy(pe)
        multi["opts"]["1"]["sel"]["multi"] = True                    # 可多选：结果牌与增益置空
        em, cm = event_peek(multi, {"kind": "event", "option": 1}, v, env.scat)
        self.assertEqual((int(em[14]), float(cm[12]), float(cm[14])), (0, 0.0, 1.0))
        # 选牌步
        obs = _select_obs(make_obs(floor=4))
        ps = compact_select(_select_result(), obs["screen"])
        self.assertEqual(sorted(ps["cands"]), ["BASH+0", "MOLTEN_FIST+0#SHARPx1"])
        (keys, fields, _), _ = decision_view("card_select", obs["screen"], _select_legal())
        t = CardTable()
        outs = []
        for f in fields:
            a = fields_to_action(f, 4)
            outs.append(select_peek(ps, a, a["card_obj"], env.cat, v, t, env.scat))
        self.assertGreater(outs[0][0], 0)
        self.assertEqual(t.keys[outs[0][0]][:2], ("MOLTEN_FIST", 1))
        self.assertEqual(outs[1][0], 0)                              # DRUM_OF_BATTLE 没有预看结果
        self.assertFalse(outs[1][3].any())
        self.assertEqual(outs[2][1], v.lookup("cand_ench", "SHARP"))  # 结果牌带附魔
        self.assertEqual(int(outs[2][2][2]), v.entity("RELIC", "ANCHOR"))
        ps["multi"] = True
        a = fields_to_action(fields[0], 4)
        self.assertFalse(select_peek(ps, a, a["card_obj"], env.cat, v, t, env.scat)[3].any())

    def test_ancient_and_deck(self):
        from laplace.models.peek_features import ancient_options_ids, deck_stats, upcoming_ancient_act
        from tests.test_macro_oracle import make_obs
        from tests.test_policy_inputs3 import _with_act
        from tests.test_ppo_pilot import _dread_obs

        v = self.env.vocab
        o = _with_act(_dread_obs(make_obs(floor=4)), 1)
        self.assertEqual(ancient_options_ids(o, v)[1:].tolist(), [0] * 6)           # 旧观测没有 ancientOptions
        o = _with_ancient_opts(o)
        o["map"]["current"] = "0,0"
        self.assertEqual(upcoming_ancient_act(o), 1)
        x = ancient_options_ids(o, v)
        self.assertEqual(x[0], v.lookup("omni_ancient", "TEZCATARA"))
        self.assertEqual(x[1:3].tolist(), [v.lookup("a_optkey", "TEZCATARA.pages.INITIAL.options.ANCHOR"), 1])   # 表外 = UNK
        self.assertEqual(x[4:7].tolist(), [v.entity("RELIC", "ANCHOR"), 0, 0])
        o2 = copy.deepcopy(o)
        o2["run"]["act"] = 2
        o2["map"]["current"] = None                                  # 第二幕刚开始、先古之民房还没进 → 本幕
        self.assertEqual(upcoming_ancient_act(o2), 1)
        o3 = copy.deepcopy(o)
        o3["run"]["act"] = 3
        self.assertEqual(ancient_options_ids(o3, v).tolist(), [0] * 7)
        f = deck_stats(o, self.env.cat)
        n = len(o["player"]["deck"])
        self.assertAlmostEqual(float(f[29]), n / 40.0)
        self.assertAlmostEqual(float(f[:6].sum()), n / 10.0, places=5)
        self.assertAlmostEqual(float(f[6:11].sum()), n / 10.0, places=5)


@unittest.skipUnless(HAVE_TORCH, "需要 numpy + torch")
class UpgradeV4Test(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        from laplace.models.macro_policy import extend_dominion
        from laplace.models.peek_features import compact_event, compact_nodes, compact_select
        from laplace.rl.ppo_pilot import DOMINIONS, load_ckpt, save_ckpt, upgrade_ckpt
        from tests.test_macro_oracle import make_obs
        from tests.test_macro_policy import _Env, _legal, _obs
        from tests.test_policy_inputs2 import _event_legal, _event_obs
        from tests.test_policy_inputs3 import _with_act
        from tests.test_ppo_pilot import _dread_obs

        warnings.simplefilter("ignore")
        cls.env = env = _Env(False)
        torch.manual_seed(5)
        with torch.no_grad():
            for p in env.model.parameters():
                p.add_(0.05 * torch.randn_like(p))
        extend_dominion(env.model, env.vocab, DOMINIONS)
        env.model.add_value_head()
        with torch.no_grad():
            env.model.v2.weight.normal_(0, 0.1)
        cls.td = tempfile.mkdtemp()
        cls.v1, cls.v3, cls.v4 = (os.path.join(cls.td, x) for x in ("v1", "v3", "v4"))
        opt = torch.optim.AdamW([p for p in env.model.parameters() if p.requires_grad], lr=1e-3)
        sum(p.sum() for p in env.model.parameters()).backward()
        opt.step()
        save_ckpt(cls.v1, env.model, env.vocab, {}, {"omni": "boss_dom"}, opt)
        upgrade_ckpt(cls.v1, cls.v3, OMNI_V3)
        m3, voc3, cv3, ex3 = load_ckpt(cls.v3)                       # v3 新支路给非零值（模拟训练过）
        with torch.no_grad():
            for n, p in m3.named_parameters():
                if n.startswith(("ahead_", "normal_", "relic_", "evq_", "ancient_", "a_ench", "a_optkey", "ev_proj", "a_proj2", "elite_")):
                    p.normal_(0, 0.05)
        opt3 = torch.optim.AdamW([p for p in m3.parameters() if p.requires_grad], lr=1e-3)
        opt3.load_state_dict(torch.load(os.path.join(cls.v3, "optim.pt")))
        sum(p.sum() for p in m3.parameters()).backward()
        opt3.step()
        save_ckpt(cls.v3, m3, voc3, cv3, ex3, opt3)
        cls.rep = upgrade_ckpt(cls.v3, cls.v4, OMNI_V4)
        base = make_obs(floor=4)
        pn, pe = compact_nodes(_nodes_result()), compact_event(_event_result())
        cls.cases = []                                               # (obs, screen, legal, peek)
        for act in (1, 2, 3):
            f = lambda o, act=act: _with_ancient_opts(_with_act(_dread_obs(o), act))
            so = f(_select_obs(base))
            cls.cases += [(f(_obs()), "card_reward", _legal(3), None), (f(_event_obs(base)), "event", _event_legal(), pe),
                          (f(_map_obs3(base)), "map", _map_legal3(), pn),
                          (so, "card_select", _select_legal(), compact_select(_select_result(), so["screen"])),
                          (f(_event_obs(base)), "event", _event_legal(), None)]          # 旧记录：没有 peek

    @staticmethod
    def _fwd(model, vocab, ver, omni, case, table=None):
        from laplace.data.policy_dataset import decision_view
        from laplace.models.macro_features import CardTable, omni_slot_ids
        from laplace.models.policy_features import encode_policy_step
        from laplace.train.train_macro_policy import batch_of

        env = UpgradeV4Test.env
        obs, screen, legal, pk = case
        (keys, fields, _), _ = decision_view(screen, obs.get("screen") or {}, legal)
        table = table or CardTable()
        st, acts = encode_policy_step(obs, fields, [0.1] * 8, env.cat, vocab, table, env.scat, env.scat, ver=ver, peek=pk)
        return model(batch_of([{"state": st, "actions": acts, "chosen": 0}], table.arrays(env.cat, vocab), omni_slot_ids(vocab, omni), "cpu"))

    def _load(self, d):
        from laplace.rl.ppo_pilot import load_ckpt

        return load_ckpt(d)

    def test_report_and_invariance(self):
        self.assertEqual((self.rep["feat_ver_before"], self.rep["feat_ver"], self.rep["added"]), (3, 4, V4))
        m3, v3, _, _ = self._load(self.v3)
        m4, v4, _, e4 = self._load(self.v4)
        self.assertEqual((e4["feat_ver"], e4["v4_groups"]), (4, V4))
        self.assertEqual({k: t for k, t in v4.tables.items() if k != "peek_room"}, v3.tables)
        for c in self.cases:
            with torch.no_grad():
                a = self._fwd(m3, v3, 3, OMNI_V3, c)
                b = self._fwd(m4, v4, 4, OMNI_V4, c)
            self.assertTrue(torch.equal(a["logp"], b["logp"]), c[1])
            self.assertTrue(torch.equal(a["value"], b["value"]), c[1])

    def _np_parity(self, d, ver, omni, model=None, vocab=None, tol=1e-5):
        from laplace.data.policy_dataset import decision_view
        from laplace.models.policy_np import load_policy

        m, v, _, _ = self._load(d)
        sc = load_policy(os.path.join(d, "policy"), catalog=self.env.raw)
        self.assertEqual((sc.model.feat_ver, sc.wants_peek), (ver, ver >= 4))
        worst = 0.0
        for c in self.cases:
            obs, screen, legal, pk = c
            (keys, fields, _), _ = decision_view(screen, obs.get("screen") or {}, legal)
            with torch.no_grad():
                lp = self._fwd(m, v, ver, omni, c)["logp"][0, :len(keys)].numpy()
            p = sc(obs, screen, keys, fields, tel=[0.1] * 8, peek=pk)
            worst = max(worst, float(np.abs(np.log(p) - lp).max()))
        self.assertLess(worst, tol, d)
        return worst

    def test_learn_parity_and_group_switch(self):
        """各组有梯度；随机化 v4 权重后存读、torch 对 NumPy；关一组只影响该组有信息的步。"""
        from laplace.rl.ppo_pilot import save_ckpt

        names = {"pk_map": "pk_map_proj.weight", "pk_rew": "pk_rew_proj.weight", "pk_ev": "pk_ev_proj.weight",
                 "pk_sel": "pk_sel_card.weight", "anc_opt": "anc_rel_proj.weight", "deck": "deck_proj.weight"}
        m4, v4, cv, ex = self._load(self.v4)
        m4.train()
        P = dict(m4.named_parameters())
        m4.zero_grad()
        sum(-self._fwd(m4, v4, 4, OMNI_V4, c)["logp"][0, 1] + self._fwd(m4, v4, 4, OMNI_V4, c)["value"].pow(2).sum()
            for c in self.cases).backward()
        for g, n in names.items():
            self.assertGreater(float(P[n].grad.abs().sum()), 0.0, g)
        with torch.no_grad():
            for n, p in m4.named_parameters():
                if n.split(".")[0] in ("pk_room_emb", "pk_evt_emb", "pk_map_proj", "pk_map_cont", "pk_rew_proj", "pk_rew_cont",
                                       "pk_ev_proj", "pk_ev_cont", "pk_sel_card", "pk_sel_ench", "pk_sel_proj", "pk_sel_cont",
                                       "anc_who_emb", "anc_opt_emb", "anc_rel_proj", "deck_proj"):
                    p.normal_(0, 0.05)
        m4.eval()
        out = os.path.join(self.td, "v4-trained")
        save_ckpt(out, m4, v4, cv, ex)
        worst = self._np_parity(out, 4, OMNI_V4)
        print(f"\n[v4 torch 对 NumPy] {len(self.cases)} 步，最大对数概率差 {worst:.2e}")
        m3, v3, _, _ = self._load(self.v3)
        # 第三幕：没有下一位先古之民；card_reward / 无 peek 事件：预看组不变
        for flag, hit in (("pk_map", {2, 7, 12}), ("pk_ev", {1, 6, 11}), ("pk_sel", {3, 8, 13})):
            m0 = copy.deepcopy(m4)
            setattr(m0.pcfg, flag, False)
            with torch.no_grad():
                dd = [float((self._fwd(m4, v4, 4, OMNI_V4, c)["logp"] - self._fwd(m0, v4, 4, OMNI_V4, c)["logp"]).abs().max())
                      for c in self.cases]
            self.assertEqual({i for i, x in enumerate(dd) if x > 0}, hit, (flag, dd))

    def test_beam_actor_peek_parity(self):
        """束搜索 --policy-actor 取预看（search/policy_actor.attach_peek）与 rl/rollout 的做法在同一局面给出相同的概率与动作；
        v3 检查点不取预看。用随机化 v4 支路的导出（NumPy 推理）与合成的外壳返回。"""
        from laplace.models.peek_features import fetch_peek
        from laplace.models.policy_np import load_policy
        from laplace.policies.neural import NeuralPolicy
        from laplace.rl.ppo_pilot import save_ckpt
        from laplace.search import policy_actor as PA

        raw = {"event_options": _event_result(), "nodes": _nodes_result(), "select_outcomes": _select_result()}

        class Sh:
            n = 0

            def call(self, cmd, **kw):
                Sh.n += 1
                return {"results": [raw[kw["queries"][0]["kind"]]]}

        m4, v4, cv, ex = self._load(self.v4)
        with torch.no_grad():
            for n, p in m4.named_parameters():
                if n.startswith(("pk_", "anc_", "deck_")):
                    p.normal_(0, 0.5)
        out = os.path.join(self.td, "v4-beam")
        save_ckpt(out, m4, v4, cv, ex)
        sc = load_policy(os.path.join(out, "policy"), catalog=self.env.raw)
        sc3 = load_policy(os.path.join(self.v3, "policy"), catalog=self.env.raw)
        changed = 0
        for obs, screen, legal, pk in self.cases:
            if pk is None:
                continue
            resp = {"screen": screen, "legal_actions": legal, "observation": obs}
            self.assertIsNone(PA.attach_peek(Sh(), copy.deepcopy(resp), sc3), screen)
            r1 = copy.deepcopy(resp)
            r1["peek"] = fetch_peek(Sh(), r1)
            ref = NeuralPolicy("Neural:x@tau=0", self.env.raw, seed="S", scorer=sc)
            k1 = ref.act(r1)
            p1 = ref.step_extra()["pol"]["probs"]
            r2 = copy.deepcopy(resp)
            n0 = Sh.n
            self.assertIsNotNone(PA.attach_peek(Sh(), r2, sc), screen)
            self.assertEqual(Sh.n, n0 + 1)
            pol = PA.new_actor(sc, self.env.raw, "S")
            self.assertEqual(PA.probe(pol, r2)[3], p1, screen)
            self.assertEqual(PA.act(pol, r2)[0], k1, screen)
            p0 = PA.probe(PA.new_actor(sc, self.env.raw, "S"), copy.deepcopy(resp))[3]
            changed += p0 != p1
        self.assertEqual(Sh.n, 2 * 9)                                # v3 一次不取；v4 每步 rollout、束搜索各取一次
        self.assertGreater(changed, 0)

    def test_old_records_without_peek(self):
        """旧步记录（没有 peek 键、观测没有 ancientOptions）：v4 编码照常，预看特征全 0。"""
        from laplace.data.policy_dataset import decision_view
        from laplace.models.macro_features import CardTable
        from laplace.models.policy_features import encode_policy_step

        _, v4, _, _ = self._load(self.v4)
        obs, screen, legal, _ = self.cases[2]
        (keys, fields, _), _ = decision_view(screen, obs["screen"], legal)
        st, acts = encode_policy_step(obs, fields, None, self.env.cat, v4, CardTable(), self.env.scat, self.env.scat, ver=4)
        for a in acts:
            self.assertFalse(a["a_pkent"].any() or a["a_pkcont"].any() or a["a_rwcont"].any() or a["a_pkroom"])

    def test_optimizer_and_order(self):
        from laplace.rl.ppo_pilot import load_ckpt, upgrade_ckpt

        m4, _, _, _ = self._load(self.v4)
        sd = torch.load(os.path.join(self.v4, "optim.pt"))
        old = torch.load(os.path.join(self.v3, "optim.pt"))
        n_old = len(old["param_groups"][0]["params"])
        names = [n for n, p in m4.named_parameters() if p.requires_grad]
        self.assertEqual(names[n_old:n_old + 4], ["pk_room_emb.weight", "pk_evt_emb.weight", "pk_map_proj.weight", "pk_map_cont.weight"])
        self.assertEqual(names[-1], "deck_proj.weight")
        torch.optim.AdamW([p for p in m4.parameters() if p.requires_grad], lr=1e-4).load_state_dict(sd)
        a = os.path.join(self.td, "sub-map")
        r = upgrade_ckpt(self.v3, a, OMNI_V3, groups4="pk_map,deck")
        self.assertEqual((r["v4_groups"], r["feat_ver"]), (["pk_map", "deck"], 4))
        with self.assertRaises(SystemExit):                          # 已有 deck，再加排在前面的 pk_ev 被拒
            upgrade_ckpt(a, os.path.join(self.td, "sub-bad"), OMNI_V3, groups4="pk_ev")
        b = os.path.join(self.td, "sub-map2")
        upgrade_ckpt(self.v3, b, OMNI_V3, groups4="pk_map")
        r = upgrade_ckpt(b, os.path.join(self.td, "sub-map2b"), OMNI_V3, groups4="pk_map,anc_opt")
        self.assertEqual(r["added"], ["anc_opt"])
        m, v, _, _ = load_ckpt(os.path.join(self.td, "sub-map2b"))
        m3, v3, _, _ = self._load(self.v3)
        for c in self.cases:
            with torch.no_grad():
                self.assertTrue(torch.equal(self._fwd(m3, v3, 3, OMNI_V3, c)["logp"], self._fwd(m, v, 4, OMNI_V3, c)["logp"]))
        with self.assertRaises(SystemExit):
            upgrade_ckpt(self.v3, os.path.join(self.td, "sub-bad2"), OMNI_V3, groups4="nope")

    def test_run_dir_inplace(self):
        import shutil

        from laplace.rl.ppo_pilot import cmd_upgrade

        rd = os.path.join(self.td, "run")
        shutil.copytree(self.v3, os.path.join(rd, "ckpt", "r032-v3"))
        json.dump({"next_round": 32, "ckpt": "ckpt/r032-v3"}, open(os.path.join(rd, "state.json"), "w"))
        cmd_upgrade(argparse.Namespace(run_dir=rd, src=None, out=None, omni=OMNI_V4, option_keys=None, groups=None, groups4=None))
        st = json.load(open(os.path.join(rd, "state.json")))
        self.assertEqual((st["ckpt"], st["next_round"]), ("ckpt/r032-v3-v4", 32))
        self.assertTrue(os.path.exists(os.path.join(rd, "state.json.bak-v3")))
        self.assertEqual(json.load(open(os.path.join(rd, "ckpt", "r032-v3-v4", "policy.json")))["feat_ver"], 4)

    def test_ablate_v4_arms(self):
        from laplace.rl.ablate_inputs2 import ablate

        rep = ablate(self.v4, os.path.join(self.td, "abl4"))
        z = {k: sorted(x["name"] for x in v["zeroed"]) for k, v in rep["variants"].items()}
        self.assertEqual(z["zero_deck"], ["deck_proj.weight"])
        self.assertEqual(z["zero_pk_sel"], ["pk_sel_card.weight", "pk_sel_cont.weight", "pk_sel_ench.weight", "pk_sel_proj.weight"])
        self.assertEqual(len(z["zero_v4"]), 16)
        self.assertEqual(rep["uncovered_v2_params"], [])
        self.assertTrue(all(v["verify"]["ok"] for v in rep["variants"].values()))
        rep3 = ablate(self.v3, os.path.join(self.td, "abl3"))
        self.assertIn("zero_v4", rep3["skipped_variants"])


if __name__ == "__main__":
    unittest.main()
