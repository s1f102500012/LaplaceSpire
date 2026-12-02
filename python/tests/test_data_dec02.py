"""数据管线 dec02 两处修改的单元测试（不起外壳）：通用文件名不按文件名合并、每簇上限按来源分别计。"""
import json
import os
import tempfile
import unittest
from collections import Counter

try:
    import numpy  # noqa: F401
    HAVE_NUMPY = True
except ImportError:
    HAVE_NUMPY = False


def _sample(cid, source, hp, seed="S1", y_win=1.0, y_hp=0.1):
    return {"combat_id": cid, "source": source, "game_mode": "Standard", "character": "IRONCLAD", "seed": seed, "act": 1,
            "encounter": "E", "hp": hp, "maxHp": 80, "deck": [{"id": "STRIKE"}], "relics": [], "potion_slots": [],
            "y_win": y_win, "y_hp": y_hp}


class PerSourceCap(unittest.TestCase):
    def _mixed(self):
        xs = [_sample(f"g{i}", "greedy", 70 - i, y_hp=0.01 * i) for i in range(5)]
        xs += [_sample(f"b{i}", "beam_other", 50 - i, y_hp=0.02 * i) for i in range(9)]
        return xs

    def test_greedy_not_crowded_out(self):
        from laplace.data.splits import K_MAX, split_and_weight
        st = Counter()
        sp = split_and_weight(self._mixed(), stats=st)
        kept = [s for v in sp.values() for s in v]
        self.assertEqual(sum(s["source"] == "greedy" for s in kept), K_MAX)
        self.assertEqual(sum(s["source"] != "greedy" for s in kept), K_MAX)
        self.assertTrue(all(s["m_kept"] == 2 * K_MAX for s in kept))
        self.assertEqual(st["src:greedy:cap_dropped"], 1)
        self.assertEqual(st["src:beam_other:cap_dropped"], 5)

    def test_old_behaviour_flag(self):
        from laplace.data.splits import K_MAX, split_and_weight
        sp = split_and_weight(self._mixed(), stats=Counter(), per_source=False)
        self.assertEqual(sum(len(v) for v in sp.values()), K_MAX)


@unittest.skipUnless(HAVE_NUMPY, "combat_dataset 需要 numpy")
class GenericNameDedup(unittest.TestCase):
    def test_same_generic_name_different_seeds_kept(self):
        from laplace.data.combat_dataset import dedup_log_files
        with tempfile.TemporaryDirectory() as d:
            paths = []
            for seed, n in (("A", 2), ("B", 3), ("A", 1)):
                sub = os.path.join(d, f"{seed}-{n}")
                os.makedirs(sub)
                p = os.path.join(sub, "best_trajectory.combat.jsonl")   # 不是可认出的束搜索目录（没有 layers.jsonl / summary.json）
                with open(p, "w") as f:
                    for i in range(n):
                        f.write(json.dumps({"run_id": f"{seed}-best", "seed": seed, "character": "IRONCLAD", "game_mode": "Standard",
                                            "ascension": 10, "combat_id": f"{seed}/c{i}"}) + "\n")
                paths.append(p)
            keep, dropped = dedup_log_files(paths)
            self.assertEqual(len(keep), 2)               # A 两份合成行数多的一份，B 保留
            self.assertEqual(len(dropped), 1)
            self.assertIn(paths[1], keep)
            self.assertIn(paths[0], keep)                # A 的 2 行版本


if __name__ == "__main__":
    unittest.main()
