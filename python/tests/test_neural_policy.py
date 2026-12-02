"""策略采样端：策略名、确定性随机数、规范化动作映射回原始键、逐步记录被 policy_dataset 读回、对数概率逐值一致。"""
import json
import os
import tempfile
import unittest

from laplace.data import policy_dataset as P
from laplace.policies import neural as N

CAT = {"cards": [{"id": c, "type": "Attack", "rarity": r, "cost": "1", "keywords": "", "vars": {}}
                 for c, r in (("A", "Rare"), ("B", "Common"), ("C", "Uncommon"), ("STRIKE", "Basic"))],
       "relics": [], "potions": []}


def card(cid, up=0):
    return {"id": cid, "upgrades": up, "type": "Attack", "rarity": "Common", "enchantment": None}


def responses():
    """一串合成的外壳响应：卡牌奖励（含重复牌）、地图、休息处、单选地图（非策略步）、奖励组（非决策界面）。"""
    out = []
    for step in range(12):
        base = {"run": {"act": 1, "floor": step + 1}, "player": {"hp": 50, "maxHp": 70, "gold": 99,
                "deck": [card("STRIKE")], "relics": [], "potionSlots": [None]}, "map": {"current": f"0,{step}"}, "step": step}
        k = step % 5
        if k == 0:
            cards = [card("A"), card("B"), card("B"), card("C")]
            legal = [{"kind": "card_reward_pick", "index": i, "card": c["id"], "upgrades": 0, "key": f"card_reward:pick:{i}:{c['id']}"}
                     for i, c in enumerate(cards)] + [{"kind": "card_reward_alt", "option": "Skip", "key": "card_reward:alt:Skip"}]
            out.append({"screen": "card_reward", "observation": dict(base, screen={"kind": "card_reward", "cards": cards}), "legal_actions": legal})
        elif k == 1:
            legal = [{"kind": "map", "col": c, "row": step, "pointType": t, "key": f"map:{c},{step}"}
                     for c, t in ((0, "Monster"), (2, "Elite"), (4, "RestSite"))]
            out.append({"screen": "map", "observation": dict(base, screen={"kind": "map"}), "legal_actions": legal})
        elif k == 2:
            legal = [{"kind": "rest", "option": i, "optionId": o, "key": f"rest:{i}:{o}"} for i, o in enumerate(("HEAL", "SMITH"))]
            out.append({"screen": "rest_site", "observation": dict(base, screen={"kind": "rest_site"}), "legal_actions": legal})
        elif k == 3:
            legal = [{"kind": "map", "col": 1, "row": step, "pointType": "Monster", "key": f"map:1,{step}"}]
            out.append({"screen": "map", "observation": dict(base, screen={"kind": "map"}), "legal_actions": legal})
        else:
            legal = [{"kind": "reward_proceed", "key": "reward:proceed"}]
            out.append({"screen": "rewards", "observation": dict(base, screen={"kind": "rewards", "rewards": []}), "legal_actions": legal})
    return out


def run_policy(name, seed="SEEDX"):
    pol = N.NeuralPolicy(name, CAT, seed=seed)
    rows = []
    for r in responses():
        key = pol.act(r)
        rows.append({"kind": "step", "run_id": "R", "step": r["observation"]["step"], "screen": r["screen"], "act": 1,
                     "floor": r["observation"]["run"]["floor"], "observation": r["observation"],
                     "legal_actions": r["legal_actions"], "action": key, "extra": dict({"policy": name}, **pol.step_extra())})
    return rows


class NameTest(unittest.TestCase):
    def test_parse(self):
        p = N.parse_name("Neural:stub-cardval@tau=0.85,base=GreedyElite#g=8")
        self.assertEqual((p["model"], p["tau"], p["base"], p["g"]), ("stub-cardval", 0.85, "GreedyElite", 8))
        self.assertEqual(N.parse_name("Neural:x")["tau"], 1.0)
        self.assertEqual(N.sample_names("Neural:x@tau=1#g=3"), ["Neural:x@tau=1#s=0", "Neural:x@tau=1#s=1", "Neural:x@tau=1#s=2"])
        self.assertEqual(N.sample_names("Neural:x#s=5"), ["Neural:x#s=5"])
        for bad in ("Neural:", "Neural:x@foo=1", "Neural:x@tau=-1", "Neural:x@base=Nope", "Neural:x#g=0"):
            with self.assertRaises(ValueError):
                N.parse_name(bad)
        self.assertEqual(P.strip_sample("Neural:x@tau=1#s=3"), "Neural:x@tau=1")


class SamplingTest(unittest.TestCase):
    def test_deterministic_and_sample_ids_differ(self):
        a = run_policy("Neural:stub-uniform@tau=1#s=0")
        b = run_policy("Neural:stub-uniform@tau=1#s=0")
        c = run_policy("Neural:stub-uniform@tau=1#s=1")
        self.assertEqual(json.dumps(a), json.dumps(b))
        self.assertNotEqual([x["action"] for x in a], [x["action"] for x in c])

    def test_raw_key_mapping_and_extra(self):
        rows = run_policy("Neural:stub-cardval@tau=0.5#s=2")
        for x in rows:
            pol = x["extra"]["pol"]
            dv, _ = P.decision_view(x["screen"], x["observation"]["screen"], x["legal_actions"])
            self.assertEqual(pol["policy_step"], dv is not None)
            if dv is None:
                continue
            keys, fields, raw2i = dv
            self.assertEqual(pol["keys"], keys)
            # 所选原始键 = 规范化到所选下标的第一个原始动作
            self.assertEqual(x["action"], P.raw_key_for(pol["chosen"], x["legal_actions"], raw2i))
            first = next(a["key"] for a in x["legal_actions"] if raw2i[a["key"]] == pol["chosen"])
            self.assertEqual(x["action"], first)
        # 重复的 B 合并成一个动作：卡牌奖励 5 个原始动作 → 4 个规范化动作
        self.assertEqual(len(rows[0]["extra"]["pol"]["keys"]), 4)

    def test_argmax(self):
        rows = run_policy("Neural:stub-cardval@tau=0#s=0")
        x = rows[0]
        self.assertEqual(x["action"], "card_reward:pick:0:A")       # 稀有牌分最高
        self.assertEqual(x["extra"]["pol"]["logp"], 0.0)


class ReadbackTest(unittest.TestCase):
    def test_dataset_reads_policy_fields_and_logp_matches(self):
        name = "Neural:stub-cardval@tau=0.85#s=1"
        rows = run_policy(name)
        d = tempfile.mkdtemp()
        os.makedirs(os.path.join(d, "logs"))
        path = os.path.join(d, "logs", "DEFECT-SEEDX-Standard-A10-Neural_stub-cardval_t0.85_Balanced_s1.macro.jsonl")
        with open(path, "w") as f:
            f.write(json.dumps({"kind": "start", "run_id": "R", "seed": "SEEDX"}) + "\n")
            for x in rows:
                f.write(json.dumps(x, separators=(",", ":")) + "\n")
            f.write(json.dumps({"kind": "end", "run_id": "R", "won": False, "final_hp": 0, "final_max_hp": 70,
                                "end": {"floor": 12}}) + "\n")
        open(os.path.join(d, "runs-0.jsonl"), "w").close()
        runs = list(P.iter_runs([d], "DEFECT"))
        self.assertEqual(len(runs), 1)
        t, ss, _ = P.extract_run(runs[0])
        self.assertEqual(t["source"], "run:Neural:stub-cardval@tau=0.85")
        pol_steps = [s for s in ss if s.get("policy_step")]
        self.assertEqual(len(pol_steps), len([x for x in rows if x["extra"]["pol"]["policy_step"]]))
        scorer = N.CardValScorer(CAT)
        by_step = {x["step"]: x for x in rows}
        for s in pol_steps:
            self.assertEqual(s["sample_id"], 1)
            self.assertFalse(s.get("policy_mismatch"))
            self.assertFalse(s["perturbed"])
            x = by_step[s["step"]]
            # 从日志里的观测重新打分 → 温度 → 对数概率，与记下的逐值一致
            probs = scorer(x["observation"], s["screen"], s["legal"], s["legal_fields"])
            self.assertLess(abs(P.policy_logp(probs, s["tau"], s["chosen"]) - s["logp"]), 1e-9)
            self.assertLess(max(abs(a - b) for a, b in zip(probs, s["probs"])), 1e-12)


if __name__ == "__main__":
    unittest.main()


class RunSamplesTest(unittest.TestCase):
    def test_g_expansion_merges_one_record(self):
        from laplace.host_client import runner as R
        calls = []

        def fake(sh, ch, seed, asc, mode, log_dir, policy="simple", **kw):
            calls.append(policy)
            return {"policy": policy, "won": policy.endswith("#s=2"), "wall_s": 1.0, "combats": 3, "mismatch_combats": 0,
                    "error": None, "aborted": None, "seed": seed}
        orig = R.run_one
        R.run_one = fake
        try:
            r = R.run_samples(None, "DEFECT", "S1", 10, "Standard", "logs", policy="Neural:stub-uniform@tau=1#g=3")
            r1 = R.run_samples(None, "DEFECT", "S1", 10, "Standard", "logs", policy="Balanced")
        finally:
            R.run_one = orig
        self.assertEqual(calls, ["Neural:stub-uniform@tau=1#s=0", "Neural:stub-uniform@tau=1#s=1", "Neural:stub-uniform@tau=1#s=2", "Balanced"])
        self.assertEqual((r["policy"], r["wins"], r["won"], r["combats"], len(r["samples"])), ("Neural:stub-uniform@tau=1#g=3", 1, True, 9, 3))
        self.assertEqual(r1["policy"], "Balanced")
