"""战斗代理模型（数据管线 / 模型 / 损失 / 评测 / 推理接口）的单元测试。不依赖 MPS、不读大数据。

在 python/ 目录下用装了 numpy + torch 的解释器：python -m unittest tests.test_combat_oracle
没有 numpy / torch 时整组跳过。

测试数据（tests/data/）：
- combat_sample.combat.jsonl：现有战斗日志里截取的 7 条（首领胜、精英败、带附魔与升级的胜场、事件战、恐惧模式用药、
  目录外遭遇 PUNCH_OFF_EVENT_ENCOUNTER、中止），去掉了 policy / segments / t / kernel_terminal 等与模型无关的大块；
- dread_sample.combat.json + dread_sample.macro.step.json：一条恐惧模式战斗与它在局外轨迹里对应那一步的观测（只留 run、
  player 的牌组 / 遗物 / 药水与官方存档里的遗物），用来测「从局外轨迹补领域与遗物计数」；
- oracle_catalog_subset.json：静态目录（formatVersion 2）里这些样本用到的条目。
"""
import copy
import json
import os
import tempfile
import unittest
import warnings
from collections import Counter

try:
    import numpy as np
    import torch

    HAVE_TORCH = True
except ImportError:  # 系统自带 python3 没有 torch
    HAVE_TORCH = False

DATA = os.path.join(os.path.dirname(__file__), "data")


def _load_jsonl(name):
    with open(os.path.join(DATA, name)) as f:
        return [json.loads(l) for l in f if l.strip()]


def _load(name):
    with open(os.path.join(DATA, name)) as f:
        return json.load(f)


@unittest.skipUnless(HAVE_TORCH, "需要 numpy + torch")
class DataPipelineTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        from laplace.data.catalog import Catalog
        from laplace.data.vocab import build_vocab
        from laplace.data import combat_dataset as D

        warnings.simplefilter("ignore")
        cls.D = D
        cls.cat = Catalog(_load("oracle_catalog_subset.json"))
        cls.raw = _load_jsonl("combat_sample.combat.jsonl")
        cls.stats = Counter()
        cls.samples = D.prepare(copy.deepcopy(cls.raw), cls.stats)
        cls.vocab = build_vocab(cls.cat, cls.samples)
        cls.vocab.warn_oov = False

    def test_filter(self):
        reasons = [self.D.filter_reason(r) for r in self.raw]
        self.assertIn("abort", reasons)
        self.assertEqual(sum(r is None for r in reasons), len(self.raw) - 1)
        bad = copy.deepcopy(self.raw[0])
        bad["start"]["deck"] = []
        self.assertEqual(self.D.filter_reason(bad), "empty_deck")
        bad = copy.deepcopy(self.raw[0])
        bad["live_won"] = None
        self.assertEqual(self.D.filter_reason(bad), "live_won_not_bool")
        bad = copy.deepcopy(self.raw[0])
        bad["live_won"], bad["afterPostCombat"] = True, {"hp": None}
        self.assertEqual(self.D.filter_reason(bad), "won_missing_afterPostCombat")

    def test_labels(self):
        by = {s["combat_id"]: s for s in self.samples}
        loss = next(s for s in self.samples if s["y_win"] == 0.0)
        self.assertEqual((loss["y_hp"], sum(loss["m_pot"])), (0.0, 0.0))
        r = next(r for r in self.raw if r["combat_id"].endswith("M0D-DEFECT-01-Dread-A10-Balanced/c011"))
        s = by[r["combat_id"]]
        exp = (r["start"]["hp"] - r["afterPostCombat"]["hp"]) / r["start"]["maxHp"]
        self.assertAlmostEqual(s["y_hp"], max(-0.2, min(1.0, exp)), places=6)
        for k, used in enumerate(r["potions_used"]):
            self.assertEqual(s["m_pot"][k], 1.0 if r["start_potion_slots"][k] is not None else 0.0)
            self.assertEqual(s["y_pot"][k], 1.0 if used is True else 0.0)
        self.assertAlmostEqual(s["y_gold"], (r["afterPostCombat"]["gold"] - r["start"]["gold"]) / 50.0)

    def test_relic_string_fallback(self):
        s = self.samples[0]
        self.assertTrue(all(x["stack"] == 1 and x["counter"] == 0 for x in s["relics"]))

    def test_encode_shapes_and_oov(self):
        from laplace.data.vocab import UNK

        self.vocab.oov.clear()
        encs = [self.D.encode(s, self.cat, self.vocab) for s in self.samples]
        e = encs[0]
        self.assertEqual(e["g_cont"].shape, (self.D.F_GLOBAL,))
        self.assertEqual(e["c_cont"].shape, (len(self.samples[0]["deck"]), self.vocab.n_card_feats))
        self.assertEqual(e["p_valid"].shape, (5,))
        self.assertEqual(int(e["p_valid"].sum()), sum(1 for x in self.samples[0]["potion_slots"] if x))
        oov = next(i for i, s in enumerate(self.samples) if s["encounter"] == "PUNCH_OFF_EVENT_ENCOUNTER")
        self.assertEqual(int(encs[oov]["g_cat"][3]), UNK)
        self.assertIn("ENC:PUNCH_OFF_EVENT_ENCOUNTER", self.vocab.oov_report()["entity"])
        ev = next(i for i, s in enumerate(self.samples) if s["parent_room"])
        self.assertEqual(float(encs[ev]["g_cont"][12]), 1.0)
        for x in encs:
            for k, v in x.items():
                if isinstance(v, np.ndarray) and v.dtype.kind == "f":
                    self.assertTrue(np.isfinite(v).all(), k)
                    self.assertNotEqual(v.dtype, np.float64, k)

    def test_card_features_upgrade_lookup(self):
        from laplace.data.combat_dataset import card_features

        bash = {"id": "STRIKE_DEFECT", "upgrades": 0}
        if "STRIKE_DEFECT" not in self.cat.cards:
            self.skipTest("子集里没有 STRIKE_DEFECT")
        f0 = card_features(bash, self.cat, self.vocab)
        f1 = card_features(dict(bash, upgrades=1), self.cat, self.vocab)
        dmg = 5 + 10  # 第一组变量是伤害
        self.assertGreater(f1[dmg], f0[dmg])
        self.assertAlmostEqual(f0[2], 1 / 4)  # 1 费
        unk = card_features({"id": "NO_SUCH_CARD", "upgrades": 2}, self.cat, self.vocab)
        self.assertEqual(sum(unk[:-4]), 0.0)
        self.assertAlmostEqual(unk[-4], 2 / 5)

    def test_collate_pad_multiple_of_8(self):
        encs = [self.D.encode(s, self.cat, self.vocab) for s in self.samples]
        b = self.D.collate(encs)
        L = 1 + 5 + b["c_id"].shape[1] + b["r_id"].shape[1]
        self.assertEqual(L % 8, 0)
        self.assertEqual(int(b["c_valid"].sum()), sum(len(s["deck"]) for s in self.samples))
        self.assertEqual(b["g_cont"].dtype, torch.float32)

    def test_truncate_long_deck(self):
        s = copy.deepcopy(self.samples[0])
        s["deck"] = s["deck"] * 10
        e = self.D.encode(s, self.cat, self.vocab)
        self.assertLessEqual(self.D.seq_len(e), self.D.L_MAX)

    def test_macro_join(self):
        rec = _load("dread_sample.combat.json")
        step = _load("dread_sample.macro.step.json")
        with tempfile.TemporaryDirectory() as d:
            p = os.path.join(d, "X.combat.jsonl")
            with open(p, "w") as f:
                f.write(json.dumps(rec) + "\n")
            with open(os.path.join(d, "X.macro.jsonl"), "w") as f:
                f.write(json.dumps({"kind": "start"}) + "\n")
                f.write(json.dumps(step) + "\n")
            st = Counter()
            r = self.D.load_records([d], stats=st)[0]
            self.assertEqual(r["dominion"], step["observation"]["run"]["dominion"])
            self.assertTrue(all(isinstance(x, dict) for x in r["start"]["relics"]))
            self.assertEqual(st["macro_join:dominion"], 1)
            # 日志里已有字段时不碰
            rec2 = dict(rec, dominion="FROM_LOG")
            with open(p, "w") as f:
                f.write(json.dumps(rec2) + "\n")
            r2 = self.D.load_records([d], stats=Counter())[0]
            self.assertEqual(r2["dominion"], "FROM_LOG")
            # 牌组对不上不补
            step2 = copy.deepcopy(step)
            step2["observation"]["player"]["deck"] = step2["observation"]["player"]["deck"][1:]
            with open(p, "w") as f:
                f.write(json.dumps(rec) + "\n")
            with open(os.path.join(d, "X.macro.jsonl"), "w") as f:
                f.write(json.dumps(step2) + "\n")
            st3 = Counter()
            r3 = self.D.load_records([d], stats=st3)[0]
            self.assertNotIn("dominion", r3)
            self.assertEqual(st3["macro_join:mismatch"], 1)

    def test_dedup_log_files(self):
        with tempfile.TemporaryDirectory() as d:
            for sub, n in (("a", 1), ("b", 3)):
                os.makedirs(os.path.join(d, sub))
                with open(os.path.join(d, sub, "R.combat.jsonl"), "w") as f:
                    f.write("".join(json.dumps(self.raw[0]) + "\n" for _ in range(n)))
            keep, dropped = self.D.dedup_log_files(self.D.expand_log_paths([d]))
            self.assertEqual(len(keep), 1)
            self.assertIn(os.path.join("b", "R.combat.jsonl"), keep[0])


@unittest.skipUnless(HAVE_TORCH, "需要 numpy + torch")
class SplitTest(unittest.TestCase):
    def _s(self, seed, enc, cid, hp=50, win=1.0, y_hp=0.1, char="IRONCLAD", act=1, deck_extra=0):
        return {"game_mode": "Standard", "character": char, "seed": seed, "act": act, "encounter": enc, "combat_id": cid,
                "hp": hp, "maxHp": 80, "deck": [{"id": "STRIKE", "upgrades": 0}] * (5 + deck_extra), "relics": [],
                "potion_slots": [None, None], "y_win": win, "y_hp": y_hp}

    def test_bucket_deterministic(self):
        from laplace.data.splits import group_bucket, split_of_bucket

        b = group_bucket("Standard", "S1")
        self.assertEqual(b, group_bucket("Standard", "S1"))
        self.assertEqual([split_of_bucket(x) for x in (0, 84, 85, 94, 95, 99)], ["train", "train", "val", "val", "test", "test"])

    def test_dedup_cap_weight_and_leak(self):
        from laplace.data.splits import assert_no_leak, split_and_weight

        xs = [self._s("S1", "E", "a", hp=50), self._s("S1", "E", "b", hp=50)]  # 完全相同 → 留 a
        xs += [self._s("S2", "E", f"c{i}", hp=40 + i, y_hp=i / 10) for i in range(7)]
        xs += [self._s("S2", "E", "loss", hp=30, win=0.0, y_hp=0.0)]
        xs += [self._s(f"T{i}", "E", f"t{i}") for i in range(60)]
        st = Counter()
        sp = split_and_weight(xs, holdout_seeds={"T0"}, stats=st)
        allk = [s for v in sp.values() for s in v]
        self.assertEqual(st["dedup_exact"], 1)
        self.assertEqual(st["holdout_removed"], 1)
        s1 = [s for s in allk if s["seed"] == "S1"]
        self.assertEqual([s["combat_id"] for s in s1], ["a"])
        s2 = [s for s in allk if s["seed"] == "S2"]
        self.assertEqual(len(s2), 4)
        self.assertIn("loss", [s["combat_id"] for s in s2])
        self.assertAlmostEqual(s2[0]["w"], 0.5)
        self.assertAlmostEqual(s2[0]["w_cw"], 0.25)
        assert_no_leak(sp)
        self.assertTrue(len(sp["val"]) + len(sp["test"]) > 0)
        bad = {"train": [{"group": "g", "seed": "x"}], "val": [{"group": "g", "seed": "x"}], "test": []}
        with self.assertRaises(AssertionError):
            assert_no_leak(bad)

    def test_group_key_ignores_character(self):
        """组键是（模式, 种子）：同名种子不论角色都落在同一侧、同一个组；簇仍按角色分开。"""
        from laplace.data.splits import assert_no_leak, split_and_weight

        chars = ["IRONCLAD", "SILENT", "DEFECT", "REGENT", "NECROBINDER"]
        xs = [self._s(f"ACCEPT-{i:02d}", "E", f"{c}-{i}", char=c) for i in range(40) for c in chars]
        sp = split_and_weight(xs, stats=Counter())
        allk = [s for v in sp.values() for s in v]
        self.assertEqual(len(allk), len(xs))
        by_seed = {}
        for s in allk:
            by_seed.setdefault(s["seed"], set()).add((s["split"], s["group"]))
        self.assertTrue(all(len(v) == 1 for v in by_seed.values()))
        self.assertEqual(next(iter(by_seed["ACCEPT-00"]))[1], "Standard|ACCEPT-00")
        self.assertEqual(len({s["cluster"] for s in allk if s["seed"] == "ACCEPT-00"}), len(chars))
        leak = assert_no_leak(sp)
        self.assertEqual(leak["seed_overlap_train_val"], 0)
        self.assertGreater(len({s["split"] for s in allk}), 1)

    def test_seed_overlap_asserted(self):
        """组不同但种子名相同（如同名种子用在两种模式下）而跨集 → 断言失败。"""
        from laplace.data.splits import assert_no_leak

        bad = {"train": [{"group": "Standard|S", "seed": "S"}], "val": [], "test": [{"group": "Dread|S", "seed": "S"}]}
        with self.assertRaises(AssertionError):
            assert_no_leak(bad)


@unittest.skipUnless(HAVE_TORCH, "需要 numpy + torch")
class ModelLossTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        from laplace.data import combat_dataset as D
        from laplace.data.catalog import Catalog
        from laplace.data.vocab import build_vocab
        from laplace.models.combat_oracle import SMOKE_OVERRIDES, OracleConfig

        warnings.simplefilter("ignore")
        cls.cat = Catalog(_load("oracle_catalog_subset.json"))
        cls.samples = D.prepare(_load_jsonl("combat_sample.combat.jsonl"))
        cls.vocab = build_vocab(cls.cat, cls.samples)
        cls.vocab.warn_oov = False
        cls.enc = [D.encode(s, cls.cat, cls.vocab) for s in cls.samples]
        cls.batch = D.collate(cls.enc)
        cls.cfg = OracleConfig.from_vocab(cls.vocab, **SMOKE_OVERRIDES)

    def test_forward_shapes(self):
        from laplace.models.combat_oracle import CombatOracleNet
        from laplace.models.combat_baseline import GlobalOnlyBaseline

        B = len(self.enc)
        for M in (CombatOracleNet, GlobalOnlyBaseline):
            torch.manual_seed(0)
            o = M(self.cfg).eval()(self.batch)
            self.assertEqual(o["win_logit"].shape, (B,))
            self.assertEqual(o["hp_logits"].shape, (B, 41))
            self.assertEqual(o["pot_logits"].shape, (B, 5))
            self.assertEqual(o["maxhp"].shape, (B,))
            for v in o.values():
                self.assertTrue(torch.isfinite(v).all())

    def test_padding_invariance(self):
        """多补几格不改变输出（掩码正确）。"""
        from laplace.data.combat_dataset import collate
        from laplace.models.combat_oracle import CombatOracleNet

        torch.manual_seed(0)
        m = CombatOracleNet(self.cfg).eval()
        one = collate(self.enc[:1])
        big = max(self.enc, key=lambda e: len(e["c_id"]) + len(e["r_id"]))
        two = collate([self.enc[0], big])
        with torch.no_grad():
            a, b = m(one), m(two)
        for k in a:
            self.assertLess(float((a[k][0] - b[k][0]).abs().max()), 1e-4, k)

    def test_hl_gauss(self):
        from laplace.models.combat_oracle import HP_CENTERS, HP_EDGES
        from laplace.train.losses import hl_gauss_targets

        y = torch.tensor([0.1, -0.2, 1.0, 0.33])
        t = hl_gauss_targets(y, torch.as_tensor(HP_EDGES))
        self.assertTrue(torch.allclose(t.sum(-1), torch.ones(4), atol=1e-5))
        self.assertEqual(int(t[0].argmax()), int(np.argmin(np.abs(HP_CENTERS - 0.1))))
        self.assertEqual(int(t[1].argmax()), 0)
        self.assertEqual(int(t[2].argmax()), 40)

    def test_loss_masking(self):
        from laplace.models.combat_oracle import CombatOracleNet
        from laplace.train.losses import total_loss

        torch.manual_seed(0)
        m = CombatOracleNet(self.cfg)
        out = m(self.batch)
        l1, _ = total_loss(out, self.batch)
        # 败局的掉血 / 药水标签随便改，不影响损失
        b2 = dict(self.batch)
        lose = self.batch["y_win"] < 0.5
        b2["y_hp"] = torch.where(lose, torch.full_like(b2["y_hp"], 0.9), b2["y_hp"])
        b2["y_pot"] = torch.where(lose[:, None], torch.ones_like(b2["y_pot"]), b2["y_pot"])
        l2, _ = total_loss(out, b2)
        self.assertAlmostEqual(float(l1), float(l2), places=5)
        l1.backward()
        self.assertTrue(all(p.grad is None or torch.isfinite(p.grad).all() for p in m.parameters()))

    def test_overfit_tiny(self):
        from laplace.train.train_combat_oracle import overfit_check

        r = overfit_check(self.cfg, self.enc, torch.device("cpu"), steps=60)
        self.assertGreater(r["drop_excess"], 0.5)

    def test_temperature(self):
        from laplace.train.losses import fit_temperature

        rng = np.random.default_rng(0)
        z = rng.normal(0, 2, 4000)
        y = (rng.random(4000) < 1 / (1 + np.exp(-z / 2.0))).astype(float)
        t, _ = fit_temperature(z, y)
        self.assertAlmostEqual(t, 2.0, delta=0.3)

    def test_save_reload_and_predict_batch(self):
        from laplace.models.combat_oracle import CombatOracleEnsemble, CombatOracleNet, load_member, save_member
        from laplace.models.query import CombatQuery

        obs = _load("map.json")["observation"]
        with tempfile.TemporaryDirectory() as d:
            ms = []
            for i in range(2):
                torch.manual_seed(i)
                m = CombatOracleNet(self.cfg).eval()
                save_member(os.path.join(d, f"member_{i}.pt"), m, 1.2)
                ms.append(m)
            self.vocab.save(os.path.join(d, "vocab.json"))
            m2, t, _ = load_member(os.path.join(d, "member_0.pt"))
            with torch.no_grad():
                a, b = ms[0](self.batch), m2(self.batch)
            self.assertEqual(t, 1.2)
            self.assertLess(max(float((a[k] - b[k]).abs().max()) for k in a), 1e-5)
            ens = CombatOracleEnsemble.load(d, self.cat)
            qs = [CombatQuery(obs=obs, encounter="NIBBITS_WEAK"),
                  CombatQuery(obs=obs, encounter="CEREMONIAL_BEAST_BOSS", target_act=2, override_hp=50),
                  CombatQuery(obs=obs, encounter="UNKNOWN_ENC")]
            ps = ens.predict_batch(qs)
            self.assertEqual(len(ps), 3)
            for p in ps:
                self.assertTrue(0 <= p.p_win_min <= p.p_win <= 1)
                self.assertAlmostEqual(sum(p.hp_loss_probs), 1.0, places=4)
                self.assertEqual(len(p.potion_used_probs), len(obs["player"]["potionSlots"]))
                self.assertGreaterEqual(p.hp_loss_aleatoric_std, 0)
            self.assertIn("entity", ps[0].oov)


@unittest.skipUnless(HAVE_TORCH, "需要 numpy + torch")
class QueryTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        from laplace.data.catalog import Catalog

        cls.cat = Catalog(_load("oracle_catalog_subset.json"))
        cls.obs = _load("map.json")["observation"]

    def test_same_act_monster(self):
        from laplace.models.query import CombatQuery, complete_query

        s = complete_query(CombatQuery(obs=self.obs, encounter="NIBBITS_WEAK"), self.cat)
        r = self.obs["run"]
        self.assertEqual((s["floor"], s["act_floor"]), (r["floor"] + 1, r["actFloor"] + 1))
        self.assertEqual((s["room_type"], s["encounter_class"], s["dominion"]), ("Monster", "weak", None))
        self.assertEqual(s["next_room_types"], [])
        self.assertIsNone(s["parent_room"])
        self.assertEqual(len(s["deck"]), len(self.obs["player"]["deck"]))

    def test_boss_floor_and_dread(self):
        from laplace.models.query import CombatQuery, complete_query

        obs = copy.deepcopy(self.obs)
        obs["run"]["gameMode"] = "Dread"
        obs["omniscient"] = {"dominions": ["D1", "D2", "D3"]}
        s = complete_query(CombatQuery(obs=obs, encounter="CEREMONIAL_BEAST_BOSS", target_act=2), self.cat)
        self.assertEqual((s["floor"], s["act_floor"], s["encounter_class"], s["dominion"]), (33, 16, "boss", None))
        self.assertEqual(sum(1 for c in s["deck"] if c["id"] == "ASCENDERS_BANE")
                         - sum(1 for c in obs["player"]["deck"] if c["id"] == "ASCENDERS_BANE"), 1)
        s2 = complete_query(CombatQuery(obs=obs, encounter="NIBBITS_WEAK", target_act=3), self.cat)
        self.assertEqual((s2["dominion"], s2["floor"], s2["act_floor"]), ("D3", 34, 1))


@unittest.skipUnless(HAVE_TORCH, "需要 numpy + torch")
class CalibrationTest(unittest.TestCase):
    def test_auroc(self):
        from laplace.eval.calibration import weighted_auroc

        self.assertEqual(weighted_auroc([0.1, 0.2, 0.8, 0.9], [0, 0, 1, 1]), 1.0)
        self.assertEqual(weighted_auroc([0.5, 0.5], [0, 1]), 0.5)
        self.assertIsNone(weighted_auroc([0.3, 0.9], [1, 1]))
        # 权重 2 等价于复制一份
        a = weighted_auroc([0.1, 0.4, 0.35, 0.8], [0, 0, 1, 1], [1, 2, 1, 1])
        b = weighted_auroc([0.1, 0.4, 0.4, 0.35, 0.8], [0, 0, 0, 1, 1])
        self.assertAlmostEqual(a, b)

    def test_ece_and_bins(self):
        from laplace.eval.calibration import reliability

        e, bins = reliability([0.05, 0.05, 0.95, 0.995], [0, 0, 1, 1])
        self.assertEqual(len(bins), 12)
        self.assertAlmostEqual(e, (2 * 0.05 + 0.05 + 0.005) / 4)
        self.assertEqual(bins[-1]["n"], 1)
        self.assertIsNone(reliability([], [])[0])

    def test_report_all_win_bucket(self):
        from laplace.eval.eval_combat_oracle import build_report, to_markdown

        samples = [{"y_win": 1.0, "y_hp": 0.1, "y_pot": [1, 0, 0, 0, 0], "m_pot": [1, 1, 0, 0, 0], "maxHp": 80, "w_cw": 1.0,
                    "cluster": f"c{i}", "encounter_class": "weak", "game_mode": "Standard", "character": "IRONCLAD", "act": 1,
                    "y_maxhp": 0.0, "y_gold": 0.0} for i in range(4)]
        pred = {"p_win": np.full(4, 0.9), "hp_mean": np.full(4, 0.12), "p_pot": np.full((4, 5), 0.3),
                "maxhp": np.zeros(4), "gold": np.zeros(4)}
        rep = build_report(samples, pred, pred)
        self.assertIsNone(rep["overall"]["raw"]["auroc_win"])
        self.assertAlmostEqual(rep["overall"]["raw"]["hp_mae"], 0.02 * 80)
        self.assertAlmostEqual(rep["overall"]["raw"]["mae_gain%"], 0.0)
        self.assertIn("N/A", to_markdown(rep))
        self.assertIsNone(rep["data_volume"])
        json.dumps(rep, default=float)

    def test_data_volume_verdict(self):
        from laplace.eval.eval_combat_oracle import data_volume_verdict as V

        self.assertEqual(V(3518, 5.0)["verdict"], "只验管线，不下结论")
        self.assertEqual(V(9999, 50.0)["verdict"], "只验管线，不下结论")
        self.assertEqual(V(10_000, 6.9)["verdict"], "排查特征接线，不停采")
        self.assertEqual(V(29_999, 7.0)["verdict"], "正常")
        self.assertEqual(V(30_000, 8.9)["verdict"], "暂停扩采，先诊断")
        self.assertEqual(V(99_999, 9.0)["verdict"], "正常")
        self.assertEqual(V(100_000, 15.0)["verdict"], "达标")
        self.assertEqual(V(250_000, 12.0)["verdict"], "未达标，继续排查")
        self.assertEqual(V(100_000, 9.9)["verdict"], "触发止损")
        self.assertIn("无法判定", V(50_000, None)["verdict"])
        self.assertIsNone(V(None, 5.0))
        self.assertIn("仅供参考", V(50_000, 12.0, split="test")["line"])

    def test_report_data_volume_section(self):
        from laplace.eval.eval_combat_oracle import build_report, to_markdown

        samples = [{"y_win": float(i % 2), "y_hp": 0.1, "y_pot": [0] * 5, "m_pot": [0] * 5, "maxHp": 80, "w_cw": 1.0,
                    "cluster": f"c{i}", "encounter_class": "weak", "game_mode": "Standard", "character": "IRONCLAD", "act": 1,
                    "y_maxhp": 0.0, "y_gold": 0.0} for i in range(4)]
        pred = {"p_win": np.full(4, 0.5), "hp_mean": np.full(4, 0.12), "p_pot": np.full((4, 5), 0.3),
                "maxhp": np.zeros(4), "gold": np.zeros(4)}
        base = dict(pred, hp_mean=np.full(4, 0.14))
        rep = build_report(samples, pred, base, n_train=20_000)
        self.assertAlmostEqual(rep["data_volume"]["mae_gain%"], 50.0)
        self.assertEqual(rep["data_volume"]["verdict"], "正常")
        md = to_markdown(rep)
        self.assertIn("## 数据量判据", md)
        self.assertIn("排查特征接线，不停采", md)


if __name__ == "__main__":
    unittest.main()
