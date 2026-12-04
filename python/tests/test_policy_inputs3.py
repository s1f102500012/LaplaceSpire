"""策略输入 v3（五组全知旁路，各组单独开关；omni = boss_dom_elite_omni 五组全开、boss_dom_elite_ahead 只开前方首领）的定向测试：
- 取值规则：ahead（槽 0 第二幕首领只在第一幕；槽 1 第三幕第一只首领只在第一 / 二幕且有第二只首领）、normal（本幕从 normalVisited 起 3 场）、
  relic（10 个袋 × 稀有度的队首，RELIC. 前缀对齐实体表）、evq（本幕从 eventsVisited 起 3 个事件，查 a_event 表）、
  ancient（下一幕先古之民，查 omni_ancient 表；最后一幕为 0）；全知消融全 0；
- v2 → v3、v1 → v3 升级前后输出严格相同（torch 与 npz）；各组有梯度、训练后能存能读；优化器状态扩张；分组升级的顺序约束；
- v2 检查点不升级时照常加载（导出不写 v3 字段、feat_ver 仍是 2）；置零消融的 v3 各臂。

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

OMNI_V3 = "boss_dom_elite_omni"
GROUPS = ["ahead", "normal", "relic", "evq", "ancient"]
# 测试目录里只有三只首领：第一幕 CEREMONIAL_BEAST、第二幕 THE_KIN、第三幕第一只 VANTOM、第三幕第二只 CEREMONIAL_BEAST
ACT2_BOSS, ACT3_BOSS, ACT3_SECOND = "THE_KIN_BOSS", "VANTOM_BOSS", "CEREMONIAL_BEAST_BOSS"
NORMALS = ["NIBBITS_WEAK", "BOWLBUGS_NORMAL", "NIBBITS_WEAK", "BOWLBUGS_NORMAL", "NIBBITS_WEAK"]
ANCIENT = ["NEOW", "TEZCATARA", "TANX"]


def _bags():
    return {"player": {"relic_id_lists": {"common": ["RELIC.ANCHOR", "RELIC.AKABEKO"], "uncommon": ["RELIC.BOWLER_HAT"],
                                          "rare": [], "shop": ["RELIC.CENTENNIAL_PUZZLE"]}},
            "shared": {"relic_id_lists": {"common": ["RELIC.BRONZE_SCALES"], "uncommon": ["RELIC.ARCANE_SCROLL"],
                                          "rare": ["RELIC.BIG_MUSHROOM"], "shop": ["RELIC.BURNING_BLOOD"], "event": [],
                                          "ancient": ["RELIC.DIVINE_RIGHT"]}}}


def _with_act(o, act, second=True):
    """改幕号并填好全知字段；second=False 去掉第三幕第二只首领（标准模式）。"""
    o = copy.deepcopy(o)
    o["run"]["act"] = act
    acts = o["omniscient"]["acts"]
    for i, a in enumerate(acts):
        a["boss"] = ("CEREMONIAL_BEAST_BOSS", ACT2_BOSS, ACT3_BOSS)[i]
        a["normal"] = list(NORMALS)
        a["normalVisited"] = 1
        a["events"] = ["SYMBIOTE", "TRASH_HEAP", "DOLL_ROOM", "PUNCH_OFF"]
        a["eventsVisited"] = 2
        a["ancient"] = ANCIENT[i]
    acts[2]["secondBoss"] = ACT3_SECOND if second else None
    o["omniscient"]["relicBags"] = _bags()
    return o


@unittest.skipUnless(HAVE_NP, "需要 numpy")
class SideInputsTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        from laplace.models.macro_features import ANCIENTS
        from tests.test_macro_policy import _Env

        warnings.simplefilter("ignore")
        cls.env = _Env(False)
        v = cls.env.vocab = copy.deepcopy(cls.env.vocab)
        v.tables["omni_ancient"] = ["<PAD>", "<UNK>"] + ANCIENTS
        v.index["omni_ancient"] = {t: i for i, t in enumerate(v.tables["omni_ancient"])}

    def test_ahead(self):
        from laplace.models.macro_features import ahead_boss_ids
        from tests.test_macro_oracle import make_obs

        v = self.env.vocab
        b2, b3 = v.entity("ENC", ACT2_BOSS), v.entity("ENC", ACT3_BOSS)
        self.assertTrue(b2 > 1 and b3 > 1 and b2 != b3)
        base = make_obs(floor=4)
        f = lambda o: list(ahead_boss_ids(o, v))
        self.assertEqual(f(_with_act(base, 1)), [b2, b3])
        self.assertEqual(f(_with_act(base, 2)), [0, b3])              # 第二幕：第二幕首领已是 act_boss
        self.assertEqual(f(_with_act(base, 3)), [0, 0])               # 第三幕：第三幕第一只已是 act_boss
        self.assertEqual(f(_with_act(base, 1, second=False)), [b2, 0])  # 标准模式：final_boss 就是第三幕首领；第二幕首领照给
        self.assertEqual(f(_with_act(base, 2, second=False)), [0, 0])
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

    def test_normal_relic_evq_ancient(self):
        from laplace.models.macro_features import (RELIC_BAG_SLOTS, event_queue_ids, next_ancient_id, normal_ids,
                                                   relic_bag_ids)
        from tests.test_macro_oracle import make_obs

        v = self.env.vocab
        E = lambda x: v.entity("ENC", x)
        o1 = _with_act(make_obs(floor=4), 1)
        self.assertEqual(list(normal_ids(o1, v)), [E(NORMALS[1]), E(NORMALS[2]), E(NORMALS[3])])
        o = copy.deepcopy(o1)
        o["omniscient"]["acts"][0]["normalVisited"] = 4                # 只剩 1 场
        self.assertEqual(list(normal_ids(o, v)), [E(NORMALS[4]), 0, 0])
        o3 = _with_act(make_obs(floor=4), 3)
        o3["omniscient"]["acts"][2]["normal"] = ["BOWLBUGS_NORMAL"] * 3
        o3["omniscient"]["acts"][2]["normalVisited"] = 0
        self.assertEqual(list(normal_ids(o3, v)), [E("BOWLBUGS_NORMAL")] * 3)   # 取的是本幕（第三幕）的列表
        # 遗物袋：槽位顺序 = RELIC_BAG_SLOTS；空袋为 0；RELIC. 前缀去掉后接实体表；队尾 / 倒数第二
        r = dict(zip(RELIC_BAG_SLOTS, relic_bag_ids(o1, v)))
        R = lambda x: v.entity("RELIC", x)
        self.assertEqual(len(RELIC_BAG_SLOTS), 13)
        self.assertEqual(r, {("player", "common", 0): R("ANCHOR"), ("player", "uncommon", 0): R("BOWLER_HAT"), ("player", "rare", 0): 0,
                             ("shared", "common", 0): R("BRONZE_SCALES"), ("shared", "uncommon", 0): R("ARCANE_SCROLL"),
                             ("shared", "rare", 0): R("BIG_MUSHROOM"),
                             ("player", "shop", -1): R("CENTENNIAL_PUZZLE"), ("player", "common", -1): R("AKABEKO"),
                             ("player", "uncommon", -1): R("BOWLER_HAT"), ("player", "rare", -1): 0,
                             ("player", "common", -2): R("ANCHOR"), ("player", "uncommon", -2): 0,   # 只有 1 件：倒数第二为空
                             ("shared", "ancient", 0): R("DIVINE_RIGHT")})
        self.assertEqual(list(relic_bag_ids({}, v)), [0] * 13)
        # 事件队列：从 eventsVisited = 2 起取 DOLL_ROOM、PUNCH_OFF，第三个没有 = 0；表外 = UNK
        self.assertEqual(list(event_queue_ids(o1, v)), [v.lookup("a_event", "DOLL_ROOM"), v.lookup("a_event", "PUNCH_OFF"), 0])
        # 先古之民：第 a 幕取 acts[a]（下一幕）；第三幕没有下一幕 = 0；表外 = UNK
        self.assertEqual(list(next_ancient_id(o1, v)), [v.lookup("omni_ancient", "TEZCATARA")])
        self.assertEqual(list(next_ancient_id(_with_act(make_obs(floor=4), 2), v)), [v.lookup("omni_ancient", "TANX")])
        self.assertEqual(list(next_ancient_id(o3, v)), [0])
        o = copy.deepcopy(o1)
        o["omniscient"]["acts"][1]["ancient"] = "SOMEONE_NEW"
        self.assertEqual(list(next_ancient_id(o, v)), [1])
        v2 = copy.deepcopy(v)
        del v2.index["omni_ancient"]
        self.assertEqual(list(next_ancient_id(o1, v2)), [0])                  # 词表没有这张表（未升级）= 0

    def test_encode_and_collate(self):
        from laplace.data.policy_dataset import decision_view
        from laplace.models.macro_features import SIDE_GROUPS, CardTable, collate_states_np, omni_slot_ids, side_inputs
        from laplace.models.policy_features import encode_policy_step
        from tests.test_macro_policy import _legal, _obs

        env, v = self.env, self.env.vocab
        o = _with_act(_obs(), 1)
        (keys, fields, _), _ = decision_view("card_reward", o["screen"], _legal(3))
        table = CardTable()
        st2, a2 = encode_policy_step(o, fields, None, env.cat, v, table, env.scat, env.scat, ver=2)
        st3, a3 = encode_policy_step(o, fields, None, env.cat, v, table, env.scat, env.scat, ver=3)
        want = side_inputs(o, v)
        for g, (key, n, _) in SIDE_GROUPS.items():
            self.assertNotIn(key, st2)                    # v2 编码不带
            self.assertEqual(list(st3[key]), list(want[key]))
            self.assertEqual(len(st3[key]), n)
        for x, y in zip(a2, a3):                          # 候选动作的特征 v2 / v3 逐项相同（v3 只多出附魔 / 苦难行号，这里都是 0）
            self.assertEqual(set(y) - set(x), {"a_cmench", "a_cmaffl"})
            self.assertEqual((y["a_cmench"], y["a_cmaffl"]), (0, 0))
            for k in x:
                self.assertTrue(np.array_equal(np.asarray(x[k]), np.asarray(y[k])), k)
        ctab = table.arrays(env.cat, v)
        b = collate_states_np([st3, st2], ctab, omni_ids=omni_slot_ids(v, OMNI_V3))
        b0 = collate_states_np([st3], ctab, omni_ids=set())   # 全知消融
        for g, (key, n, _) in SIDE_GROUPS.items():
            self.assertEqual(b[key].tolist(), [list(want[key]), [0] * n])
            self.assertEqual(b0[key].tolist(), [[0] * n])


def _shop_obs():
    from tests.test_macro_oracle import make_obs

    o = make_obs(floor=4, screen="shop")
    card = lambda cid, up=0, ench=None, growth=None: {"id": cid, "upgrades": up, "type": "Attack", "rarity": "Common",
                                                      "enchantment": ench, "affliction": None, "growth": growth}
    o["screen"] = {"kind": "shop", "shop": [
        {"entry": 0, "cost": 50, "kind": "card", "card": card("MOLTEN_FIST", 1)},
        {"entry": 1, "cost": 55, "kind": "card", "card": card("BASH", 0, {"id": "SHARP", "amount": 2})},
        {"entry": 2, "cost": 60, "kind": "card", "card": card("DRUM_OF_BATTLE")},
        {"entry": 3, "cost": 150, "kind": "relic", "relic": "ANCHOR"}]}
    legal = [{"kind": "shop_buy", "entry": e["entry"], "entryKind": e["kind"], "item": (e.get("card") or {}).get("id") or e.get("relic"),
              "cost": e["cost"], "key": f"shop:{e['entry']}"} for e in o["screen"]["shop"]]
    legal.append({"kind": "shop_leave", "key": "shop:leave"})
    return o, legal


@unittest.skipUnless(HAVE_NP, "需要 numpy")
class CardFieldsTest(unittest.TestCase):
    """商店牌 / 选牌候选的升级、附魔、苦难、成长：fields 写全；v2 编码对新字段视而不见；v3 编码用上；旧步记录按缺省。"""

    @classmethod
    def setUpClass(cls):
        from tests.test_macro_policy import _Env

        warnings.simplefilter("ignore")
        cls.env = _Env(False)

    def _enc(self, obs, fields, ver, table=None):
        from laplace.models.macro_features import CardTable
        from laplace.models.policy_features import encode_policy_step

        e = self.env
        return encode_policy_step(obs, fields, None, e.cat, e.vocab, table or CardTable(), e.scat, e.scat, ver=ver)[1]

    def _same(self, a, b):
        """逐项比；只有一边有的键只能是 v3 的附魔 / 苦难行号（v3 对 v2 比时），且必须是 0。"""
        for x, y in zip(a, b):
            for k in set(x) ^ set(y):
                self.assertIn(k, ("a_cmench", "a_cmaffl"))
                if (x.get(k) or y.get(k)):
                    return False
            for k in set(x) & set(y):
                if not np.array_equal(np.asarray(x[k]), np.asarray(y[k])):
                    return False
        return True

    def test_shop_card_fields(self):
        from laplace.data.policy_dataset import decision_view
        from laplace.models.macro_features import CardTable

        o, legal = _shop_obs()
        (keys, fields, _), _ = decision_view("shop", o["screen"], legal)
        f = {x["item"]: x for x in fields if x.get("entry_kind") == "card"}
        self.assertEqual((f["MOLTEN_FIST"]["upgrades"], f["MOLTEN_FIST"]["ench"]), (1, None))
        self.assertEqual((f["BASH"]["upgrades"], f["BASH"]["ench"]), (0, "SHARPx2"))
        self.assertNotIn("upgrades", [x for x in fields if x.get("entry_kind") == "relic"][0])
        old = [{k: v for k, v in x.items() if k not in ("upgrades", "ench", "affl", "growth")} for x in fields]
        # v2：新字段不读，与旧步记录逐项相同
        self.assertTrue(self._same(self._enc(o, fields, 2), self._enc(o, old, 2)))
        self.assertTrue(self._same(self._enc(o, old, 3), self._enc(o, old, 2)))   # 旧步记录在 v3 下按缺省，与 v2 相同、不报错
        t3, t2 = CardTable(), CardTable()
        a3 = self._enc(o, fields, 3, t3)
        a2 = self._enc(o, old, 3, t2)
        self.assertEqual(float(a3[0]["a_cont"][2]), 0.5)          # 升级 1 → min(1, 4) / 2
        self.assertEqual(float(a2[0]["a_cont"][2]), 0.0)
        self.assertEqual(t3.keys[a3[1]["a_ctok"]][2:4], ("SHARP", 2))   # 牌键带上附魔
        self.assertEqual(t2.keys[a2[1]["a_ctok"]][2], None)
        self.assertTrue(self._same(a3[2:], a2[2:]))                # 无升级无附魔的牌、遗物、离店：不变

    def test_card_select_and_reward_fields(self):
        from laplace.data.policy_dataset import decision_view
        from laplace.models.macro_features import CardTable
        from tests.test_macro_oracle import make_obs

        o = make_obs(floor=4, screen="card_select")
        opts = [{"id": "BASH", "upgrades": 1, "enchantment": {"id": "SHARP", "amount": 2}, "affliction": None, "growth": None},
                {"id": "MOLTEN_FIST", "upgrades": 0, "enchantment": None, "affliction": None, "growth": 3},
                {"id": "DRUM_OF_BATTLE", "upgrades": 0, "enchantment": None, "affliction": None, "growth": None}]
        o["screen"] = {"kind": "card_select", "options": opts, "context": {"kind": "FromDeckForTransformation"}}
        legal = [{"kind": "card_select_pick", "index": i, "card": c["id"], "key": f"sel:{i}"} for i, c in enumerate(opts)]
        (keys, fields, _), _ = decision_view("card_select", o["screen"], legal)
        self.assertEqual([(f["ench"], f["growth"]) for f in fields], [("SHARPx2", None), (None, 3), (None, None)])
        old = [{k: v for k, v in f.items() if k not in ("ench", "affl", "growth")} for f in fields]
        self.assertTrue(self._same(self._enc(o, fields, 2), self._enc(o, old, 2)))   # v2：新字段不读
        self.assertTrue(self._same(self._enc(o, old, 3), self._enc(o, old, 2)))      # 旧步记录在 v3 下按缺省
        t3, t2 = CardTable(), CardTable()
        a3, a2 = self._enc(o, fields, 3, t3), self._enc(o, old, 3, t2)
        k3, k2 = t3.keys[a3[0]["a_ctok"]], t2.keys[a2[0]["a_ctok"]]
        self.assertEqual((k3[2:4], k2[2:4]), (("SHARP", 2), (None, None)))           # 附魔进牌键
        self.assertEqual((t3.keys[a3[1]["a_ctok"]][6], t2.keys[a2[1]["a_ctok"]][6]), (3, None))   # 成长进牌键
        # 第三张（无附魔无成长）：特征相同；两张牌表行号可能不同（状态里的牌先占了行），比牌键
        strip = lambda xs: [{k: v for k, v in x.items() if k != "a_ctok"} for x in xs]
        self.assertTrue(self._same(strip(a3[2:]), strip(a2[2:])))
        self.assertEqual(t3.keys[a3[2]["a_ctok"]], t2.keys[a2[2]["a_ctok"]])
        # 卡牌奖励：以前就有 ench；v3 另带 growth / affl
        o2 = make_obs(floor=4, screen="card_reward")
        o2["screen"] = {"kind": "card_reward", "cards": opts}
        legal2 = [{"kind": "card_reward_pick", "index": i, "card": c["id"], "key": f"r:{i}"} for i, c in enumerate(opts)]
        legal2.append({"kind": "card_reward_alt", "option": "Skip", "key": "r:skip"})
        (_, f2, _), _ = decision_view("card_reward", o2["screen"], legal2)
        self.assertEqual(f2[1]["growth"], 3)
        old2 = [{k: v for k, v in f.items() if k not in ("affl", "growth")} for f in f2]
        self.assertTrue(self._same(self._enc(o2, f2, 2), self._enc(o2, old2, 2)))


@unittest.skipUnless(HAVE_TORCH, "需要 numpy + torch")
class UpgradeV3Test(unittest.TestCase):
    """小模型：v1 检查点 → v2（boss_dom_elite，v2 支路给非零值模拟训练过）→ v3（五组全开）；另测 v1 → v3 直升、分组升级。"""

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
        cls.v1, cls.v2, cls.v3, cls.v13 = (os.path.join(cls.td, x) for x in ("v1", "v2", "v3", "v1to3"))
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
        self.assertEqual((self.rep["feat_ver_before"], self.rep["feat_ver"], self.rep["added"]), (2, 3, ["cand_mods"] + GROUPS))
        self.assertEqual(self.rep["params_new"] - self.rep["params_old"], 7)
        self.assertEqual(self.rep13["added"], ["inputs2", "elite_side", "cand_mods"] + GROUPS)
        _, v3, _, e3 = self._load(self.v3)
        self.assertEqual((e3["feat_ver"], e3["omni"], e3["omni_before"], e3["side_groups"]), (3, OMNI_V3, "boss_dom_elite", GROUPS))
        self.assertEqual(v3.tables["omni_ancient"][2:], ["DARV", "NEOW", "NONUPEIPE", "OROBAS", "PAEL", "TANX", "TEZCATARA", "VAKUU"])

    def test_strict_invariance_v2_to_v3(self):
        m2, v2, _, _ = self._load(self.v2)
        m3, v3, _, _ = self._load(self.v3)
        self.assertEqual({k: t for k, t in v3.tables.items() if k not in ("omni_ancient", "cand_ench", "cand_affl")}, v2.tables)
        self.assertEqual(v3.tables["cand_affl"], ["<PAD>", "<UNK>"])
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

    def _np_parity(self, d, ver, omni, tol=1e-5):
        from laplace.data.policy_dataset import decision_view
        from laplace.models.policy_np import load_policy

        m, v, _, _ = self._load(d)
        sc = load_policy(os.path.join(d, "policy"), catalog=self.env.raw)
        self.assertEqual(sc.model.feat_ver, ver)
        for c in self.cases:
            obs, screen, legal = c
            (keys, fields, _), _ = decision_view(screen, obs.get("screen") or {}, legal)
            with torch.no_grad():
                lp = self._fwd(m, v, ver, omni, c)["logp"][0, :len(keys)].numpy()
            p = sc(obs, screen, keys, fields, tel=[0.1] * 8)
            self.assertLess(float(np.abs(np.log(p) - lp).max()), tol, (d, screen))

    def test_npz_parity_v3_and_v2(self):
        self._np_parity(self.v3, 3, OMNI_V3)
        self._np_parity(self.v2, 2, "boss_dom_elite")

    def test_v2_passthrough(self):
        """v2 检查点不升级：pcfg / json 不写 v3 字段、feat_ver 仍是 2、模型没有 v3 参数。"""
        from laplace.models.macro_policy import V3_PCFG_KEYS

        meta = json.load(open(os.path.join(self.v2, "policy.json")))
        self.assertEqual(meta["feat_ver"], 2)
        self.assertFalse(set(meta["pcfg"]) & set(V3_PCFG_KEYS))
        ck = torch.load(os.path.join(self.v2, "policy.pt"), weights_only=False)
        self.assertFalse(set(ck["pcfg"]) & set(V3_PCFG_KEYS))
        m2, _, _, _ = self._load(self.v2)
        self.assertFalse(any(k.startswith(("ahead_", "normal_", "relic_", "evq_", "ancient_")) for k in m2.state_dict()))
        p3 = json.load(open(os.path.join(self.v3, "policy.json")))["pcfg"]
        self.assertTrue(p3["ahead_side"] and p3["normal_side"] and p3["relic_side"] and p3["evq_side"] and p3["n_ancient"] == 10)

    def test_new_params_learn_and_roundtrip(self):
        """每组新参数都有梯度（空的组严格为 0）；一步更新后存了再读逐位相同，npz 也跟上；关掉某组只影响该组非空的步。"""
        from laplace.data.policy_dataset import decision_view
        from laplace.models.policy_np import load_policy
        from laplace.rl.ppo_pilot import save_ckpt

        names = {"ahead": "ahead_proj.weight", "normal": "normal_proj.weight", "relic": "relic_proj.weight",
                 "evq": "evq_emb.weight", "ancient": "ancient_emb.weight"}
        m3, v3, cv, ex = self._load(self.v3)
        m3.train()
        P = dict(m3.named_parameters())
        grads = {g: [] for g in names}
        for c in self.cases:
            m3.zero_grad()
            o = self._fwd(m3, v3, 3, OMNI_V3, c)
            (-o["logp"][0, 1] + o["value"].pow(2).sum()).backward()
            for g, n in names.items():
                grads[g].append(float(P[n].grad.abs().sum()))
        # cases（各 3 个界面）：恐惧第 1 幕、恐惧第 2 幕、恐惧第 3 幕、标准第 1 幕
        for g in ("normal", "relic", "evq"):
            self.assertTrue(all(x > 0 for x in grads[g]), (g, grads[g]))
        for g in ("ahead", "ancient"):                      # 第三幕两组都空 → 梯度严格为 0
            self.assertTrue(all(x > 0 for x in grads[g][:6] + grads[g][9:]) and all(x == 0 for x in grads[g][6:9]), (g, grads[g]))
        # 分槽位：前方首领权重左半（槽 0 第二幕首领）在第二幕没有梯度
        d = self.env.model.ocfg.d_model
        m3.zero_grad()
        (-self._fwd(m3, v3, 3, OMNI_V3, self.cases[3])["logp"][0, 1]).backward()
        g = P["ahead_proj.weight"].grad
        self.assertEqual(float(g[:, :d].abs().sum()), 0.0)
        self.assertGreater(float(g[:, d:].abs().sum()), 0.0)
        opt = torch.optim.AdamW([p for p in m3.parameters() if p.requires_grad], lr=1e-2)
        opt.load_state_dict(torch.load(os.path.join(self.v3, "optim.pt")))
        m3.zero_grad()
        loss = sum(-self._fwd(m3, v3, 3, OMNI_V3, c)["logp"][0, 1] for c in self.cases)
        loss.backward()
        opt.step()
        for n in names.values():
            self.assertGreater(float(P[n].abs().sum()), 0.0, n)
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
        for flag in ("ahead_side", "n_ancient"):            # 关掉一组：只有该组非空的步输出变
            m0 = copy.deepcopy(m4)
            setattr(m0.pcfg, flag, 0)
            with torch.no_grad():
                dd = [float((self._fwd(m4, v4, 3, OMNI_V3, c)["logp"] - self._fwd(m0, v4, 3, OMNI_V3, c)["logp"]).abs().max())
                      for c in self.cases]
            self.assertTrue(all(x > 0 for x in dd[:6] + dd[9:]) and all(x == 0 for x in dd[6:9]), (flag, dd))

    def test_evq_does_not_touch_action_event_emb(self):
        """事件队列组用独立嵌入：在候选动作没有事件的步（卡牌奖励）上，就算 evq_emb 非零，a_event 嵌入也拿不到梯度。"""
        m3, v3, _, _ = self._load(self.v3)
        with torch.no_grad():
            m3.evq_emb.weight.normal_(0, 0.1)
        m3.train()
        c = self.cases[0]                                    # 恐惧第 1 幕卡牌奖励
        o = self._fwd(m3, v3, 3, OMNI_V3, c)
        (-o["logp"][0, 1] + o["value"].pow(2).sum()).backward()
        self.assertGreater(float(m3.evq_emb.weight.grad.abs().sum()), 0.0)
        g = m3.a_event.weight.grad
        self.assertTrue(g is None or float(g.abs().sum()) == 0.0)

    def test_cand_mods(self):
        """候选牌附魔嵌入：升级后（零初始化）关不关这条支路输出逐位相同；训练后只改带附魔的候选；npz 一致。"""
        from laplace.data.policy_dataset import decision_view
        from laplace.models.policy_np import load_policy
        from laplace.rl.ppo_pilot import save_ckpt
        from tests.test_macro_oracle import make_obs
        from tests.test_ppo_pilot import _dread_obs

        o = _with_act(_dread_obs(make_obs(floor=4, screen="card_select")), 1)
        opts = [{"id": "BASH", "upgrades": 0, "enchantment": {"id": "SHARP", "amount": 2}, "affliction": None, "growth": None},
                {"id": "MOLTEN_FIST", "upgrades": 0, "enchantment": {"id": "NOT_IN_TABLE", "amount": 1}, "affliction": None, "growth": None},
                {"id": "DRUM_OF_BATTLE", "upgrades": 0, "enchantment": None, "affliction": None, "growth": None}]
        o["screen"] = {"kind": "card_select", "options": opts, "context": {"kind": "FromDeckForTransformation"}}
        legal = [{"kind": "card_select_pick", "index": i, "card": c["id"], "key": f"sel:{i}"} for i, c in enumerate(opts)]
        case = (o, "card_select", legal)
        m3, v3, cv, ex = self._load(self.v3)
        from laplace.models.policy_features import encode_policy_step
        from laplace.models.macro_features import CardTable
        (keys, fields, _), _ = decision_view("card_select", o["screen"], legal)
        acts = encode_policy_step(o, fields, None, self.env.cat, v3, CardTable(), self.env.scat, self.env.scat, ver=3)[1]
        self.assertEqual([a["a_cmench"] for a in acts], [v3.lookup("cand_ench", "SHARP"), 1, 0])   # 表外 = UNK
        off = copy.deepcopy(m3)
        off.pcfg.n_cand_ench = 0
        with torch.no_grad():
            self.assertTrue(torch.equal(self._fwd(m3, v3, 3, OMNI_V3, case)["logp"], self._fwd(off, v3, 3, OMNI_V3, case)["logp"]))
        m3.train()
        o_ = self._fwd(m3, v3, 3, OMNI_V3, case)
        (-o_["logp"][0, 2]).backward()
        g = m3.a_ench_emb.weight.grad
        self.assertGreater(float(g[v3.lookup("cand_ench", "SHARP")].abs().sum()), 0.0)
        self.assertEqual(float(g[0].abs().sum()), 0.0)
        with torch.no_grad():
            m3.a_ench_emb.weight.normal_(0, 0.1)
            m3.a_ench_emb.weight[0].zero_()
        m3.eval()
        out = os.path.join(self.td, "v3-cand")
        save_ckpt(out, m3, v3, cv, ex)
        sc = load_policy(os.path.join(out, "policy"), catalog=self.env.raw)
        with torch.no_grad():
            lp = self._fwd(m3, v3, 3, OMNI_V3, case)["logp"][0, :len(keys)].numpy()
        p = sc(o, "card_select", keys, fields, tel=[0.1] * 8)
        self.assertLess(float(np.abs(np.log(p) - lp).max()), 1e-5)
        # 只有带附魔的候选 token 变了
        from laplace.train.train_macro_policy import batch_of
        from laplace.models.macro_features import omni_slot_ids
        t = CardTable()
        st, acts = encode_policy_step(o, fields, [0.1] * 8, self.env.cat, v3, t, self.env.scat, self.env.scat, ver=3)
        b = batch_of([{"state": st, "actions": acts, "chosen": 0}], t.arrays(self.env.cat, v3), omni_slot_ids(v3, OMNI_V3), "cpu")
        off.load_state_dict(m3.state_dict(), strict=False)
        with torch.no_grad():
            d = (m3.action_tokens(b) - off.action_tokens(b)).abs().amax(-1)[0]
        self.assertTrue(d[0] > 0 and d[1] > 0 and d[2] == 0, d)

    def test_optimizer_expanded(self):
        m3, _, _, _ = self._load(self.v3)
        params = [p for p in m3.parameters() if p.requires_grad]
        sd = torch.load(os.path.join(self.v3, "optim.pt"))
        old = torch.load(os.path.join(self.v2, "optim.pt"))
        n_old = len(old["param_groups"][0]["params"])
        names = [n for n, p in m3.named_parameters() if p.requires_grad]
        self.assertEqual(names[n_old:], ["a_ench_emb.weight", "a_affl_emb.weight", "ahead_proj.weight", "normal_proj.weight", "relic_proj.weight", "evq_emb.weight",
                                         "ancient_emb.weight"])
        for i, st in old["state"].items():
            self.assertTrue(torch.equal(sd["state"][i]["exp_avg"], st["exp_avg"]))
            self.assertTrue(torch.equal(sd["state"][i]["exp_avg_sq"], st["exp_avg_sq"]))
        opt = torch.optim.AdamW(params, lr=1e-4)
        opt.load_state_dict(sd)
        sum(p.sum() for p in params).backward()
        opt.step()

    def test_group_subsets(self):
        """分组开关：只开 ahead（boss_dom_elite_ahead）→ 之后再加 relic,ancient（排在后面，可以）；反过来先有 relic 再加 ahead 被拒。"""
        from laplace.rl.ppo_pilot import load_ckpt, upgrade_ckpt

        a = os.path.join(self.td, "sub-ahead")
        r = upgrade_ckpt(self.v2, a, "boss_dom_elite_ahead")
        self.assertEqual(r["side_groups"], ["ahead"])
        b = os.path.join(self.td, "sub-ahead-relic")
        r = upgrade_ckpt(a, b, OMNI_V3, groups="ahead,relic,ancient")
        self.assertEqual((r["added"], r["side_groups"]), (["relic", "ancient"], ["ahead", "relic", "ancient"]))
        m, v, _, e = load_ckpt(b)
        self.assertEqual(e["side_groups"], ["ahead", "relic", "ancient"])
        self.assertFalse(m.pcfg.normal_side or m.pcfg.evq_side)
        self._np_parity(b, 3, OMNI_V3)
        m2, v2, _, _ = load_ckpt(self.v2)
        for c in self.cases:                                # 两次升级叠起来仍与 v2 逐位相同
            with torch.no_grad():
                self.assertTrue(torch.equal(self._fwd(m2, v2, 2, "boss_dom_elite", c)["logp"], self._fwd(m, v, 3, OMNI_V3, c)["logp"]))
        sd = torch.load(os.path.join(b, "optim.pt"))        # 优化器状态与构造顺序对得上
        torch.optim.AdamW([p for p in m.parameters() if p.requires_grad], lr=1e-4).load_state_dict(sd)
        c_ = os.path.join(self.td, "sub-relic")
        upgrade_ckpt(self.v2, c_, OMNI_V3, groups=["relic"])
        with self.assertRaises(SystemExit):
            upgrade_ckpt(c_, os.path.join(self.td, "sub-bad"), OMNI_V3, groups="ahead,relic")
        with self.assertRaises(SystemExit):
            upgrade_ckpt(self.v2, os.path.join(self.td, "sub-bad2"), OMNI_V3, groups="nope")

    def test_upgrade_again_refused_and_old_torch_rejects(self):
        from laplace.models.macro_oracle import MacroConfig
        from laplace.models.macro_policy import V3_PCFG_KEYS, MacroPolicyNet, PolicyConfig
        from laplace.rl.ppo_pilot import upgrade_ckpt

        with self.assertRaises(SystemExit):
            upgrade_ckpt(self.v3, os.path.join(self.td, "again"), OMNI_V3)
        with self.assertRaises(SystemExit):             # v2 → v2（同一 omni）也不用升
            upgrade_ckpt(self.v2, os.path.join(self.td, "again2"))
        ck = torch.load(os.path.join(self.v3, "policy.pt"), weights_only=False)
        p = {k: v for k, v in ck["pcfg"].items() if k not in V3_PCFG_KEYS}
        with self.assertRaises(RuntimeError):           # 不认识 v3 字段的结构读 v3 权重：state_dict 多出键，加载失败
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
        cmd_upgrade(argparse.Namespace(run_dir=rd, src=None, out=None, omni=OMNI_V3, option_keys=None, groups=None))
        st = json.load(open(os.path.join(rd, "state.json")))
        self.assertEqual((st["ckpt"], st["next_round"]), ("ckpt/r029-v3", 29))
        self.assertTrue(os.path.exists(os.path.join(rd, "state.json.bak-v2")))
        self.assertEqual(json.load(open(os.path.join(rd, "ckpt", "r029-v3", "policy.json")))["feat_ver"], 3)

    def test_ablate_v3_arms(self):
        from laplace.rl.ablate_inputs2 import ablate

        rep = ablate(self.v3, os.path.join(self.td, "abl3"))
        z = {k: [x["name"] for x in v["zeroed"]] for k, v in rep["variants"].items()}
        self.assertEqual(z["zero_ahead"], ["ahead_proj.weight"])
        self.assertEqual(z["zero_normal"], ["normal_proj.weight"])
        self.assertEqual(z["zero_relic"], ["relic_proj.weight"])
        self.assertEqual(z["zero_evq"], ["evq_emb.weight"])
        self.assertEqual(z["zero_ancient"], ["ancient_emb.weight"])
        self.assertEqual(z["zero_cand"], ["a_affl_emb.weight", "a_ench_emb.weight"])
        self.assertEqual(sorted(z["zero_v3"]), sorted(["a_ench_emb.weight", "a_affl_emb.weight", "ahead_proj.weight", "normal_proj.weight", "relic_proj.weight",
                                                       "evq_emb.weight", "ancient_emb.weight"]))
        self.assertTrue(set(z["zero_v3"]) < set(z["zero_all"]))
        self.assertEqual(rep["uncovered_v2_params"], [])
        self.assertTrue(all(v["verify"]["ok"] for v in rep["variants"].values()))
        rep1 = ablate(self.v3, os.path.join(self.td, "abl3only"), only=["zero_relic"])
        self.assertEqual(list(rep1["variants"]), ["zero_relic"])
        rep2 = ablate(self.v2, os.path.join(self.td, "abl2"))          # v2 检查点：v3 各臂自动跳过，其余四臂照旧
        self.assertEqual(sorted(rep2["variants"]), ["zero_all", "zero_elite", "zero_event", "zero_map"])
        self.assertIn("zero_v3", rep2["skipped_variants"])
        self.assertIn("zero_ahead", rep2["skipped_variants"])


if __name__ == "__main__":
    unittest.main()
