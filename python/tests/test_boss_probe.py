"""首领探针的纯函数：战损口径（TEST_SUBJECT 三阶段折算）、首领目标、筛局面规则。宿主相关的路径由 checks/debug_paths 的加牌场景覆盖。"""
import json
import os
import tempfile
import unittest

from laplace.eval import boss_probe as B


class ProbeTest(unittest.TestCase):
    def test_loss_and_test_subject(self):
        self.assertAlmostEqual(B.loss_of({"won": True, "hp_lost": 20, "max_hp": 80}), 0.25)
        self.assertAlmostEqual(B.loss_of({"won": False, "end_enemy_hp_ratio": 0.4, "boss": "QUEEN_BOSS"}), 1.4)
        # 第二阶段剩 100：剩余 = 100 + 313，按 636 折算；原字段（100/111）被忽略
        r = {"won": False, "boss": "TEST_SUBJECT_BOSS", "end_enemy_hp": 100, "end_enemy_max_hp": 212, "end_enemy_hp_ratio": 0.9}
        self.assertAlmostEqual(B.enemy_left_ratio(r), 413 / 636)
        self.assertLessEqual(B.enemy_left_ratio(dict(r, end_enemy_hp=300, end_enemy_max_hp=313, end_enemy_hp_ratio=2.7)), 1.0)

    def test_targets(self):
        obs = {"omniscient": {"acts": [{"act": 1, "boss": "A1"}, {"act": 2, "boss": "A2"},
                                       {"act": 3, "boss": "QUEEN_BOSS", "secondBoss": "TEST_SUBJECT_BOSS"}]}}
        self.assertEqual(B.boss_targets({"kind": "pre_boss1", "act": 1}, obs), [("A1", 1, "current")])
        t = dict((b, rel) for b, _, rel in B.boss_targets({"kind": "pre_boss3", "act": 3}, obs))
        self.assertEqual(t, {"QUEEN_BOSS": "current", "TEST_SUBJECT_BOSS": "future", "AEONGLASS_BOSS": "counterfactual"})
        t = dict((b, rel) for b, _, rel in B.boss_targets({"kind": "pre_boss3b", "act": 3}, obs))
        self.assertEqual(t["TEST_SUBJECT_BOSS"], "current")
        self.assertEqual([b for b, _, _ in B.boss_targets({"kind": "act1future", "act": 1}, obs)], ["A2", "QUEEN_BOSS", "TEST_SUBJECT_BOSS"])

    def test_screen_keep(self):
        rows = []
        for run, vals in (("easy", [(True, 5), (True, 6), (True, 2)]), ("hopeless", [(False, 0)] * 3), ("mid", [(True, 40), (False, 0), (True, 3)])):
            for b, (won, lost) in zip(("AEONGLASS_BOSS", "QUEEN_BOSS", "TEST_SUBJECT_BOSS"), vals):
                rows.append({"run": run, "pos": "pre_boss3", "boss": b, "card": None, "won": won, "hp_lost": lost, "max_hp": 80})
        p = os.path.join(tempfile.mkdtemp(), "probes.jsonl")
        with open(p, "w") as f:
            for r in rows:
                f.write(json.dumps(r) + "\n")
        keep, _ = B.screen_keep(p)
        self.assertEqual(keep, {("mid", "pre_boss3")})


if __name__ == "__main__":
    unittest.main()
