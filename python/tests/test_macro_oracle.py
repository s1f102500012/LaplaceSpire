"""局外估值头（特征 / 样本抽取 / 切分 / 模型 / 评测工具）的单元测试。不依赖 MPS、不读大数据。

在 python/ 目录下：python -m unittest tests.test_macro_oracle（没有 numpy / torch 时整组跳过）。
观测是按 docs/host/protocol.md 的字段手写的最小样例；静态目录用 tests/data/oracle_catalog_subset.json。
"""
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

DATA = os.path.join(os.path.dirname(__file__), "data")
CATALOG = os.path.join(DATA, "oracle_catalog_subset.json")


def _map():
    # 第 0 行两格 → 第 1 行（精英 / 休息）→ 第 2 行首领
    return {"nodes": [
        {"col": 0, "row": 0, "type": "Monster", "children": ["0,1"]},
        {"col": 2, "row": 0, "type": "Unknown", "children": ["0,1", "2,1"]},
        {"col": 0, "row": 1, "type": "Elite", "children": ["1,2"]},
        {"col": 2, "row": 1, "type": "RestSite", "children": ["1,2"]},
        {"col": 1, "row": 2, "type": "Boss", "children": []},
    ], "visited": [], "current": None, "boss": "1,2", "secondBoss": None}


def make_obs(floor=5, act=1, hp=50, max_hp=80, seed="T-1", character="IRONCLAD", screen="map", n_extra=0):
    deck = [{"id": "STRIKE_IRONCLAD", "upgrades": 0, "type": "Attack", "rarity": "Basic"} for _ in range(4)]
    deck += [{"id": "BASH", "upgrades": 1, "type": "Attack", "rarity": "Basic"}]
    deck += [{"id": "MOLTEN_FIST", "upgrades": 0, "type": "Attack", "rarity": "Common"} for _ in range(n_extra)]
    acts = [{"act": i + 1, "dominion": None, "elite": ["BYGONE_EFFIGY_ELITE", "KNIGHTS_ELITE", "INFESTED_PRISMS_ELITE"],
             "eliteVisited": 1, "boss": b, "secondBoss": ("VANTOM_BOSS" if i == 2 else None)}
            for i, b in enumerate(["CEREMONIAL_BEAST_BOSS", "THE_KIN_BOSS", "CEREMONIAL_BEAST_BOSS"])]
    return {
        "screenKind": screen,
        "run": {"character": character, "seed": seed, "ascension": 10, "gameMode": "Standard", "act": act,
                "floor": floor, "actFloor": floor, "dominion": None},
        "player": {"hp": hp, "maxHp": max_hp, "gold": 120, "deck": deck,
                   "relics": [{"id": "ANCHOR", "stack": 1, "counter": None}, {"id": "AKABEKO", "stack": 1, "counter": 3}],
                   "potionSlots": ["CURE_ALL", None, None]},
        "map": _map(),
        "omniscient": {"acts": acts},
        "screen": {"kind": screen},
    }


def write_run(path, seed, won, death_floor, character="IRONCLAD", n=6, policy="Balanced"):
    with open(path, "w") as f:
        f.write(json.dumps({"kind": "start", "run_id": f"{character}-{seed}-{policy}"}) + "\n")
        for i in range(n):
            o = make_obs(floor=i + 1, hp=60 - i, seed=seed, character=character)
            f.write(json.dumps({"kind": "step", "step": i, "screen": "map", "observation": o,
                                "legal_actions": [{"key": "map:0,0"}, {"key": "map:2,0"}]}) + "\n")
        f.write(json.dumps({"kind": "end", "run_id": f"{character}-{seed}-{policy}", "won": won, "aborted": False,
                            "death_act": None if won else 3, "death_floor": None if won else death_floor,
                            "final_hp": 40 if won else 0, "final_max_hp": 80, "policy_tags": [policy],
                            "end": {"hp": 40, "maxHp": 80}}) + "\n")


@unittest.skipUnless(HAVE_TORCH, "需要 numpy + torch")
class FeatureTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        from laplace.data.catalog import Catalog
        from laplace.models.macro_features import CardTable, build_macro_vocab

        warnings.simplefilter("ignore")
        cls.cat = Catalog.load(CATALOG)
        cls.vocab = build_macro_vocab(cls.cat)
        cls.vocab.warn_oov = False
        cls.table = CardTable()

    def test_map_summary(self):
        from laplace.models.macro_features import map_summary

        m = _map()
        s = map_summary(m)
        self.assertAlmostEqual(s[0], 1 / 5)  # 1 个精英
        self.assertAlmostEqual(s[1], 1 / 5)  # 1 个休息
        self.assertAlmostEqual(s[3], 1 / 8)  # 1 个问号
        self.assertAlmostEqual(s[4], 0 / 12)  # 问号 → 休息 → 首领：0 场普通 / 精英战
        m["current"] = "0,0"
        s = map_summary(m)
        self.assertAlmostEqual(s[4], 1 / 12)  # 只能走精英
        self.assertAlmostEqual(s[1], 0.0)

    def test_encode_shapes_and_omni(self):
        from laplace.models.macro_features import F_MACRO_GLOBAL, N_POT, encode_state, omni_tokens

        o = make_obs()
        e = encode_state(o, self.cat, self.vocab, self.table)
        self.assertEqual(e["g_cont"].shape, (F_MACRO_GLOBAL,))
        self.assertEqual(e["p_id"].shape, (N_POT,))
        self.assertEqual(len(e["c_tok"]), 5)
        self.assertEqual(len(set(e["c_tok"].tolist())), 2)  # 打击 ×4 共用一个牌键
        self.assertEqual(e["r_cont"].shape, (2, 4))
        slots = [s for s, _ in omni_tokens(o)]
        # 下一个未打精英从 eliteVisited=1 起：KNIGHTS、INFESTED_PRISMS；再加本幕首领、第三幕首领与第二首领
        self.assertEqual(slots, ["act_elite_1", "act_elite_2", "act_boss", "act3_boss", "act3_second_boss", "final_boss"])
        self.assertTrue(np.all(e["g_cont"][-9:] == 0))  # 威胁特征留 0
        self.assertTrue(np.isfinite(e["g_cont"]).all())

    def test_collate_masks(self):
        from laplace.models.macro_features import (COMBAT_FEAT_OFFSET, G_CAT_FINAL_BOSS, collate_states, encode_state,
                                                   omni_slot_ids)

        es = [encode_state(make_obs(n_extra=k), self.cat, self.vocab, self.table, combat_feats=[1.0] * 9) for k in (0, 3)]
        ctab = self.table.arrays(self.cat, self.vocab)
        b = collate_states(es, ctab, omni_ids=None, use_combat=False)
        L = 1 + 5 + b["c_id"].shape[1] + b["r_id"].shape[1] + b["o_id"].shape[1]
        self.assertEqual(L % 8, 0)
        self.assertTrue(bool(b["o_valid"].any()))
        self.assertTrue(float(b["g_cont"][:, COMBAT_FEAT_OFFSET:].abs().sum()) == 0.0)
        b2 = collate_states(es, ctab, omni_ids=omni_slot_ids(self.vocab, "none"), use_combat=True)
        self.assertFalse(bool(b2["o_valid"].any()))
        self.assertTrue(bool((b2["g_cat"][:, G_CAT_FINAL_BOSS] == 0).all()))
        self.assertTrue(float(b2["g_cont"][:, COMBAT_FEAT_OFFSET:].sum()) == 18.0)
        # boss 模式：只剩本幕首领与最终首领两个 token；full 模式（v1 全量）不含 final_boss
        b3 = collate_states(es, ctab, omni_ids=omni_slot_ids(self.vocab, "boss"))
        self.assertEqual(b3["o_valid"].sum(1).tolist(), [2, 2])
        b4 = collate_states(es, ctab, omni_ids=omni_slot_ids(self.vocab, "full"))
        self.assertEqual(b4["o_valid"].sum(1).tolist(), [5, 5])
        # token dropout 0.5：大约减半
        rng = np.random.default_rng(0)
        es8 = es * 32
        b5 = collate_states(es8, ctab, omni_ids=omni_slot_ids(self.vocab, "boss"), omni_dropout=0.5, rng=rng)
        frac = float(b5["o_valid"].sum()) / (2 * len(es8))
        self.assertTrue(0.3 < frac < 0.7, frac)

    def test_source_and_linear(self):
        from laplace.models.macro_features import F_LIN, G_CAT_SOURCE, encode_state
        from laplace.search.scoring import Cat, node_scores

        o = make_obs()
        with open(CATALOG) as f:
            sc = node_scores(o, Cat(json.load(f)))
        e = encode_state(o, self.cat, self.vocab, self.table, source="GreedyElite", v0=sc)
        self.assertEqual(int(e["g_cat"][G_CAT_SOURCE]), self.vocab.lookup("source", "GreedyElite"))
        self.assertEqual(e["x_lin"].shape, (F_LIN,))
        self.assertAlmostEqual(float(e["x_lin"][0]), 50 / 80, places=5)
        e2 = encode_state(o, self.cat, self.vocab, self.table, source="SomethingNew")
        self.assertEqual(int(e2["g_cat"][G_CAT_SOURCE]), 1)  # 新策略名 → <UNK>


@unittest.skipUnless(HAVE_TORCH, "需要 numpy + torch")
class DatasetTest(unittest.TestCase):
    def test_labels(self):
        from laplace.data.macro_dataset import labels_of

        w = labels_of({"won": True, "end": {"hp": 80, "maxHp": 80}}, act=2)
        self.assertEqual((w["y_win"], w["y_act"], w["y_r48"]), (1.0, 1.0, 1.0))
        self.assertAlmostEqual(w["y_prog"], 1.0)
        d = labels_of({"won": False, "death_act": 3, "death_floor": 49}, act=3)
        self.assertEqual((d["y_win"], d["y_act"], d["y_r48"]), (0.0, 0.0, 1.0))
        self.assertAlmostEqual(d["y_prog"], 0.75 + 0.025)
        d = labels_of({"won": False, "death_act": 2, "death_floor": 30}, act=1)
        self.assertEqual((d["y_act"], d["y_r48"]), (1.0, 0.0))

    def test_extract_assign_folds(self):
        from laplace.data import macro_dataset as M

        with tempfile.TemporaryDirectory() as td:
            beam = os.path.join(td, "beam", "Standard", "IRONCLAD", "S-1")
            os.makedirs(beam)
            write_run(os.path.join(beam, "best_trajectory.macro.jsonl"), "S-1", True, None)
            logs = os.path.join(td, "greedy", "logs")
            os.makedirs(logs)
            write_run(os.path.join(logs, "a.macro.jsonl"), "S-1", False, 20, policy="Balanced")
            write_run(os.path.join(logs, "b.macro.jsonl"), "S-1", False, 25, policy="GreedyElite")
            write_run(os.path.join(logs, "c.macro.jsonl"), "S-2", False, 10, policy="Balanced")
            with open(os.path.join(logs, "d.macro.jsonl"), "w") as f:  # 没有 end 记录：不收
                f.write(json.dumps({"kind": "start"}) + "\n")
            cache = M.build_cache([("v0", os.path.join(td, "beam"))], [os.path.join(td, "greedy")], CATALOG,
                                  os.path.join(td, "c.pkl"), workers=1, log=lambda *a: None)
            self.assertEqual(len(cache["runs"]), 4)
            self.assertEqual(cache["stats"]["greedy:no_end"], 1)
            M.assign(cache, 5)
            sm = cache["samples"]
            self.assertEqual(len(sm), 24)
            M.assert_folds_no_leak(sm)
            # 同一颗种子 S-1 在束搜索与贪心里落在同一折
            self.assertEqual(len({s["fold"] for s in sm if s["seed_key"] == "Standard:S-1"}), 1)
            g1 = [s for s in sm if s["family"] == "greedy" and s["seed_key"] == "Standard:S-1"]
            b1 = [s for s in sm if s["family"] == "beam"]
            self.assertAlmostEqual(b1[0]["w"], 1.0)  # 6 步 ≤ 30
            self.assertAlmostEqual(g1[0]["w"], 0.25)
            for k in range(5):
                M.assert_split_no_leak(M.fold_split(sm, k, 5))
            inv = {(r["family"], r["version"]): r for r in M.inventory(cache)}
            self.assertEqual(inv[("beam", "v0")]["won"], 1)

    def test_seed_weight_cap(self):
        from laplace.data import macro_dataset as M

        cache = {"runs": [{"family": "beam", "game_mode": "Standard", "character": "X", "seed": "A"}],
                 "samples": [{"run": 0} for _ in range(120)]}
        M.assign(cache, 5)
        self.assertAlmostEqual(cache["samples"][0]["w"], 1 / 2.0)  # 1/sqrt(120/30)


@unittest.skipUnless(HAVE_TORCH, "需要 numpy + torch")
class ModelTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        from laplace.data.catalog import Catalog
        from laplace.models.macro_features import CardTable, build_macro_vocab, encode_state

        warnings.simplefilter("ignore")
        cls.cat = Catalog.load(CATALOG)
        cls.vocab = build_macro_vocab(cls.cat)
        cls.vocab.warn_oov = False
        cls.table = CardTable()
        cls.items = [encode_state(make_obs(n_extra=k, hp=30 + k), cls.cat, cls.vocab, cls.table, source="beam") for k in range(4)]
        for it, y in zip(cls.items, (0, 1, 0, 1)):
            it.update({"y_win": y, "y_prog": 0.5, "y_act": y, "y_r48": y, "w": 1.0, "y_boss_loss": 0.3,
                       "y_next_loss": float("nan"), "y_elite_loss": 0.1})
        cls.ctab = cls.table.arrays(cls.cat, cls.vocab)

    def _model(self, residual=False):
        from laplace.models.macro_oracle import SMOKE_OVERRIDES, MacroConfig, MacroOracleNet

        torch.manual_seed(0)
        cfg = MacroConfig.from_vocab(self.vocab, **SMOKE_OVERRIDES)
        cfg.dropout = 0.0
        cfg.residual = residual
        return MacroOracleNet(cfg).eval()

    def test_forward_and_card_order_invariance(self):
        from laplace.train.train_macro_oracle import Opts, batch_of

        m = self._model()
        b = batch_of(self.items, self.ctab, Opts(), "cpu")
        with torch.no_grad():
            o = m(b)
        for k, v in o.items():
            self.assertEqual(tuple(v.shape), (4,))
            self.assertTrue(torch.isfinite(v).all())
        shuffled = copy.deepcopy(self.items)
        for it in shuffled:
            it["c_tok"] = it["c_tok"][::-1].copy()
            it["r_id"], it["r_rar"], it["r_cont"] = it["r_id"][::-1].copy(), it["r_rar"][::-1].copy(), it["r_cont"][::-1].copy()
        with torch.no_grad():
            o2 = m(batch_of(shuffled, self.ctab, Opts(), "cpu"))
        self.assertLess(float((o["v_win_logit"] - o2["v_win_logit"]).abs().max()), 1e-5)

    def test_save_reload_and_loss(self):
        from laplace.models.macro_oracle import load_member, save_member
        from laplace.train.train_macro_oracle import Opts, batch_of, predict, value_loss

        m = self._model()
        b = batch_of(self.items, self.ctab, Opts(), "cpu")
        loss, parts = value_loss(m(b), b)
        self.assertTrue(torch.isfinite(loss))
        self.assertEqual(set(parts), {"win", "a_boss", "a_next", "a_elite"})
        self.assertEqual(parts["a_next"], 0.0)  # 全是 nan → 掩码掉
        with tempfile.TemporaryDirectory() as td:
            p = os.path.join(td, "m.pt")
            save_member(p, m, 1.3)
            m2, t, _ = load_member(p)
            self.assertEqual(t, 1.3)
            a = predict(m, self.items, self.ctab, Opts(), "cpu")["v_win_logit"]
            c = predict(m2, self.items, self.ctab, Opts(), "cpu")["v_win_logit"]
            self.assertEqual(float(np.abs(a - c).max()), 0.0)


    def test_residual_starts_at_linear(self):
        from laplace.train.train_macro_oracle import Opts, batch_of, init_linear

        m = self._model(residual=True)
        tr = [dict(it, w=1.0, y_win=float(i < 3), y_act=float(i < 3), y_r48=float(i < 3)) for i, it in enumerate(self.items)] * 8
        init_linear(m, tr)
        b = batch_of(self.items, self.ctab, Opts(), "cpu")
        with torch.no_grad():
            o, base = m(b), m.linear_only(b)
        self.assertLess(float((o["v_win_logit"] - base["v_win_logit"]).abs().max()), 1e-6)
        self.assertGreater(float(base["v_win_logit"].abs().max()), 0.0)


@unittest.skipUnless(HAVE_TORCH, "需要 numpy + torch")
class AuxPairTest(unittest.TestCase):
    def test_aux_targets(self):
        from laplace.data.macro_dataset import aux_targets

        comb = [{"step": 3, "act": 1, "floor": 3, "room": "Monster", "loss": 0.1, "won": True},
                {"step": 8, "act": 1, "floor": 9, "room": "Elite", "loss": 0.3, "won": True},
                {"step": 12, "act": 1, "floor": 17, "room": "Boss", "loss": 0.2, "won": True},
                {"step": 20, "act": 2, "floor": 20, "room": "Elite", "loss": 1.2, "won": False}]
        end = {"won": False, "death_act": 2}
        t = aux_targets(comb, 5, 1, end)
        self.assertAlmostEqual(t["y_boss_loss"], 0.2)
        self.assertAlmostEqual(t["y_next_loss"], 0.25)
        self.assertAlmostEqual(t["y_elite_loss"], 0.3)
        t = aux_targets(comb, 15, 2, end)  # 死在第二幕首领之前
        self.assertEqual(t["y_boss_loss"], 1.2)
        self.assertEqual(t["y_elite_loss"], 1.2)
        t = aux_targets(comb, 13, 1, end)  # 本幕首领已打完
        self.assertTrue(np.isnan(t["y_boss_loss"]) and np.isnan(t["y_next_loss"]))
        self.assertTrue(np.isnan(aux_targets(None, 0, 1, end)["y_boss_loss"]))

    def test_telemetry_no_future(self):
        from laplace.data.macro_dataset import telemetry

        comb = [{"step": 3, "act": 1, "floor": 3, "room": "Monster", "loss": 0.0, "won": True, "potions": 1},
                {"step": 8, "act": 1, "floor": 9, "room": "Elite", "loss": 0.3, "won": True, "potions": 0},
                {"step": 12, "act": 1, "floor": 17, "room": "Boss", "loss": 0.2, "won": True, "potions": 2},
                {"step": 20, "act": 2, "floor": 20, "room": "Elite", "loss": 1.2, "won": False, "potions": 0}]
        t = telemetry(comb, 9, 1)  # 只看到前两场
        self.assertAlmostEqual(float(t[0]), 0.15, places=5)
        self.assertEqual((float(t[1]), float(t[3])), (1.0, 0.0))
        self.assertAlmostEqual(float(t[4]), 0.1)
        self.assertAlmostEqual(float(t[5]), 0.1)
        self.assertAlmostEqual(float(t[6]), 0.5)
        t = telemetry(comb, 13, 2)  # 进第二幕：本幕还没打，上一场首领 0.2
        self.assertEqual(float(t[1]), 0.0)
        self.assertAlmostEqual(float(t[2]), 0.2, places=5)
        self.assertEqual(float(t[3]), 1.0)
        self.assertTrue(np.all(telemetry(comb, 3, 1) == 0))  # 当前步那场不算
        self.assertTrue(np.all(telemetry(None, 9, 1) == 0))
        self.assertAlmostEqual(float(telemetry(comb, 9, 1)[7]), 2 / 20)  # 已打 2 场

    def test_read_combats_potions_by_slot(self):
        from laplace.data.macro_dataset import read_combats

        rec = {"kind": "combat", "macro_step": 4, "act": 1, "floor": 3, "room_type": "Elite", "live_won": True,
               "start": {"hp": 50, "maxHp": 80}, "kernel_terminal": {"hp": 40, "maxHp": 80}, "potions_used": [False, True, None]}
        with tempfile.TemporaryDirectory() as td:
            p = os.path.join(td, "x.combat.jsonl")
            with open(p, "w") as f:
                f.write(json.dumps(rec) + "\n")
            c = read_combats(p)
        self.assertEqual(c[0]["potions"], 1)  # [false,true,null] 记 1，不是槽位数 3
        self.assertAlmostEqual(c[0]["loss"], 10 / 80)

    def test_sibling_pairs_excludes_beam_cut(self):
        from laplace.data.macro_dataset import sibling_pairs

        def b(i, parent, **kw):
            return dict({"branch_id": i, "parent_id": parent}, **kw)
        layers = [
            {"depth": 1, "survivors": [b("A", "R"), b("B", "R"), b("C", "R")], "pruned": [], "won": []},
            {"depth": 2, "survivors": [], "won": [b("A1", "A")],
             "pruned": [b("B1", "B", prune_reason="died"), b("C1", "C", prune_reason="died"),
                        b("C2", "C", prune_reason="beam_cut")]},
        ]
        with tempfile.TemporaryDirectory() as td:
            p = os.path.join(td, "layers.jsonl")
            with open(p, "w") as f:
                for L in layers:
                    f.write(json.dumps(L) + "\n")
            pairs, st = sibling_pairs(p)
        # C 的子树里有 beam_cut 叶子，不算战死，不进成对
        self.assertEqual([(a["branch_id"], d["branch_id"]) for a, d, _ in pairs], [("A", "B")])
        self.assertEqual(st["sibling_unknown"], 1)


@unittest.skipUnless(HAVE_TORCH, "需要 numpy + torch")
class EvalToolsTest(unittest.TestCase):
    def test_logreg_and_weights(self):
        from laplace.eval.eval_macro_oracle import apply_logreg, fit_logreg, seed_equal_weights, within_floor_auroc

        rng = np.random.default_rng(0)
        x = rng.normal(size=(2000, 1))
        y = (rng.random(2000) < 1 / (1 + np.exp(-2 * x[:, 0]))).astype(float)
        beta = fit_logreg(x, y, np.ones(2000))
        self.assertAlmostEqual(beta[0], 2.0, delta=0.3)
        self.assertTrue(np.all((apply_logreg(beta, x) > 0) & (apply_logreg(beta, x) < 1)))
        w = seed_equal_weights(np.array(["a", "a", "b"]))
        self.assertEqual(w.tolist(), [0.5, 0.5, 1.0])
        # 层数完全决定标签时，同层内 AUROC 不可算（每层单类）→ None；按分数完全排序时为 1
        fl = np.array([1, 1, 2, 2])
        self.assertIsNone(within_floor_auroc(np.array([0, 0, 1, 1.0]), np.array([0, 0, 1, 1.0]), np.ones(4), fl))
        self.assertEqual(within_floor_auroc(np.array([0, 1, 0, 1.0]), np.array([0, 1, 0, 1.0]), np.ones(4), fl), 1.0)


if __name__ == "__main__":
    unittest.main()
