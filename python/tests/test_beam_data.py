"""束搜索产出接入数据管线与采数据驱动器的单元测试（不起外壳）。在 python/ 目录下：python3 -m unittest discover -s tests

样本 tests/data/beam_out/ 截自一局真实的束宽 4 束搜索（BEAM-IRONCLAD-01）：combats.jsonl 4 场（2 场在最终分支上、
2 场在其它分支上），best_trajectory.combat.jsonl 是最终分支那 2 场的重走日志，layers.jsonl 只留前 3 层的几条分支。
"""
import json
import os
import shutil
import tempfile
import unittest
from collections import Counter
from unittest import mock

from laplace.collect import beam as B
from laplace.collect import common as C
from laplace.collect import plan as P
from laplace.collect import shard as S
from laplace.collect import verify as V
from laplace.host_client import guard

try:
    import numpy  # noqa: F401
    HAVE_NUMPY = True
except ImportError:
    HAVE_NUMPY = False

HERE = os.path.dirname(os.path.abspath(__file__))
BEAM_OUT = os.path.join(HERE, "data", "beam_out")
SEED_DIR = os.path.join(BEAM_OUT, "Standard", "IRONCLAD", "BEAM-IRONCLAD-01")
GREEDY = os.path.join(HERE, "data", "combat_sample.combat.jsonl")


def _rows(p):
    with open(p) as f:
        return [json.loads(l) for l in f if l.strip()]


def _write_rows(p, rows):
    with open(p, "w") as f:
        for r in rows:
            f.write(json.dumps(r, ensure_ascii=False) + "\n")


@unittest.skipUnless(HAVE_NUMPY, "需要 numpy")
class BeamDatasetTest(unittest.TestCase):
    def setUp(self):
        from laplace.data import combat_dataset as D
        self.D = D
        self.tmp = tempfile.mkdtemp()

    def tearDown(self):
        shutil.rmtree(self.tmp)

    def copy_out(self, name):
        dst = os.path.join(self.tmp, name)
        shutil.copytree(BEAM_OUT, dst)
        return dst, os.path.join(dst, "Standard", "IRONCLAD", "BEAM-IRONCLAD-01")

    def test_expand_and_dedup_by_seed_dir(self):
        D = self.D
        paths = D.expand_log_paths([BEAM_OUT])
        self.assertEqual(sorted(os.path.basename(p) for p in paths), ["best_trajectory.combat.jsonl", "combats.jsonl"])
        # 同一局在两个批次目录里各有一份（重跑 / 换束宽）：文件都留，读入时按开战根合并
        a, sa = self.copy_out("a")
        b, sb = self.copy_out("b")
        rows = _rows(os.path.join(sa, "combats.jsonl"))
        other = json.loads(json.dumps(rows[2]))
        other["segments"][0]["rootSha"] = "2222222222222222"   # 另一批多出来的一场（不同的根）
        _write_rows(os.path.join(sa, "combats.jsonl"), rows[:2] + [other])
        keep, dropped = D.dedup_log_files(D.expand_log_paths([a, b]))
        self.assertEqual((len(keep), dropped), (4, []))
        st = Counter()
        recs = D.load_records([a, b], stats=st)
        self.assertEqual(len(recs), 5)
        self.assertEqual(st["beam:root_dup_dropped"], 2)
        self.assertEqual(st["beam:seeds_merged_from_several_dirs"], 1)
        self.assertEqual(len({r["combat_id"] for r in recs}), 5)
        self.assertEqual([r["_origin"] for r in recs].count("beam_final"), 2)
        # poisoned 下的、没有 layers / summary 的 combats.jsonl 不收
        os.makedirs(os.path.join(self.tmp, "poisoned"))
        shutil.copytree(sa, os.path.join(self.tmp, "poisoned", "x", "Standard", "IRONCLAD", "BEAM-IRONCLAD-01"))
        os.makedirs(os.path.join(self.tmp, "plain"))
        shutil.copy(os.path.join(sa, "combats.jsonl"), os.path.join(self.tmp, "plain", "combats.jsonl"))
        found = D.expand_log_paths([self.tmp])
        self.assertFalse(any("poisoned" in p or "plain" in p for p in found))

    def test_load_marks_source_and_drops_duplicates(self):
        st = Counter()
        recs = self.D.load_records([BEAM_OUT], stats=st)
        self.assertEqual(len(recs), 4)
        self.assertEqual([r["_origin"] for r in recs], ["beam_final", "beam_other", "beam_other", "beam_final"])
        self.assertEqual(st["beam:traj_dup_dropped"], 2)
        self.assertEqual(st["beam:seed_dirs"], 1)
        self.assertEqual(st["src:beam_final:records"], 2)
        ids = [r["combat_id"] for r in recs]
        self.assertEqual(len(set(ids)), 4)
        self.assertTrue(all(i.startswith("IRONCLAD-BEAM-IRONCLAD-01-Standard-A10-beam4/") for i in ids))
        self.assertEqual(recs[0]["beam_combat_id"], "1-0-0/c0")
        # 新字段齐全：顶层领域、遗物对象（计数）、牌的成长值
        for r in recs:
            self.assertIn("dominion", r)
            self.assertTrue(all(isinstance(x, dict) and "counter" in x for x in r["start"]["relics"]))
            self.assertTrue(all("growth" in c for c in r["start"]["deck"]))

    def test_same_root_once_different_root_twice(self):
        out, sd = self.copy_out("o")
        cp = os.path.join(sd, "combats.jsonl")
        rows = _rows(cp)
        # 同一个开战根在另一条分支里又真解了一次（同一层两个任务并发撞上同一场）→ 只算一次
        dup = dict(rows[1], combat_id="2-5-0/c0", branch_id="2-5-0", depth=2)
        # 同一个遭遇、开战状态不同（根不同）→ 算两个样本
        diff = json.loads(json.dumps(rows[2]))
        diff["combat_id"], diff["branch_id"] = "2-6-0/c0", "2-6-0"
        diff["segments"][0]["rootSha"] = "0000000000000000"
        diff["start"]["hp"] -= 3
        _write_rows(cp, rows + [dup, diff])
        # 最终轨迹里有一个 combats.jsonl 里没有的根 → 作为 beam_final 收进来
        tp = os.path.join(sd, "best_trajectory.combat.jsonl")
        tr = _rows(tp)
        tr[1]["segments"][0]["rootSha"] = "1111111111111111"
        _write_rows(tp, tr)
        st = Counter()
        recs = self.D.load_records([out], stats=st)
        self.assertEqual(st["beam:root_dup_dropped"], 1)
        self.assertEqual(st["beam:traj_only"], 1)
        self.assertEqual(len(recs), 4 + 1 + 1)
        self.assertEqual(sum(r["_origin"] == "beam_final" for r in recs), 2)   # rows[3] 的根不再在最终轨迹里，traj 那条补进来
        self.assertEqual(len({r["combat_id"] for r in recs}), len(recs))

    def test_incomplete_seed_dir_skipped(self):
        out, sd = self.copy_out("o")
        os.remove(os.path.join(sd, "summary.json"))
        st = Counter()
        self.assertEqual(self.D.load_records([out], stats=st), [])
        self.assertEqual(st["beam:incomplete_seed_dirs"], 1)

    def test_greedy_unchanged_and_mixed(self):
        D = self.D
        st0 = Counter()
        g0 = D.load_records([GREEDY], stats=st0)
        self.assertTrue(all(r["_origin"] == "greedy" for r in g0))
        self.assertTrue(all(s["source"] == "greedy" and s["beam_depth"] is None for s in D.prepare(g0)))
        st = Counter()
        mixed = D.load_records([GREEDY, BEAM_OUT], stats=st)
        self.assertEqual(len(mixed), len(g0) + 4)
        self.assertEqual([r["combat_id"] for r in mixed[:len(g0)]], [r["combat_id"] for r in g0])   # 贪心部分次序不变
        self.assertEqual(st["src:greedy:records"], len(g0))

    def test_split_same_side_and_source_stats(self):
        from laplace.data.splits import assert_no_leak, source_table, split_and_weight
        st = Counter()
        samples = self.D.prepare(self.D.load_records([GREEDY, BEAM_OUT], stats=st), st)
        beam = [s for s in samples if s["source"] != "greedy"]
        self.assertEqual({s["beam_depth"] for s in beam} - {None}, {1, 3})
        # 再造 7 条同簇（同局同幕同遭遇）的兄弟分支：每簇上限 4，按来源计数
        base = beam[1]
        for i in range(7):
            x = dict(base, combat_id=f"{base['combat_id']}-sib{i}", hp=base["hp"] - 1 - i, y_hp=0.01 * i, source="beam_other")
            samples.append(x)
        sp = split_and_weight(samples, stats=st)
        assert_no_leak(sp)
        beam_kept = [s for v in sp.values() for s in v if s["source"] != "greedy"]
        self.assertEqual(len({s["split"] for s in beam_kept}), 1)       # 同一颗种子的所有分支在同一侧
        self.assertEqual(len({s["group"] for s in beam_kept}), 1)
        self.assertEqual(st["beam:clusters_capped"], 1)
        # 这个簇原有 3 条（开局三条先古之民分支都打同一只 SHRINKER_BEETLE_WEAK）+ 7 条 = 10 条，留 4 条
        self.assertEqual(st["src:beam_other:cap_dropped"] + st["src:beam_final:cap_dropped"], 6)
        rows = {r["source"]: r for r in source_table(st)}
        self.assertEqual(rows["beam_final"]["kept"] + rows["beam_final"]["cap_dropped"], 2)
        self.assertEqual(rows["greedy"]["kept"] + rows["beam_final"]["kept"] + rows["beam_other"]["kept"],
                         sum(len(v) for v in sp.values()))
        from laplace.data.splits import cluster_of
        ck = "|".join(str(x) for x in cluster_of(base))
        capped = [s for s in beam_kept if s["cluster"] == ck]
        self.assertEqual(len(capped), 4)
        self.assertAlmostEqual(capped[0]["w"], 0.5)

    def test_eval_report_has_source_stratum(self):
        import numpy as np
        from laplace.eval.eval_combat_oracle import build_report, to_markdown
        samples = [{"y_win": 1.0, "y_hp": 0.1, "y_pot": [0] * 5, "m_pot": [0] * 5, "maxHp": 80, "w_cw": 1.0, "cluster": f"c{i}",
                    "y_maxhp": 0.0, "y_gold": 0.0, "source": src} for i, src in enumerate(["beam_final", "beam_other", "beam_other"])]
        samples.append({k: v for k, v in samples[0].items() if k != "source"} | {"cluster": "old"})   # 旧 samples.pkl：没有 source
        n = len(samples)
        pred = {"p_win": np.full(n, 0.9), "hp_mean": np.full(n, 0.1), "p_pot": np.zeros((n, 5)), "maxhp": np.zeros(n), "gold": np.zeros(n)}
        rep = build_report(samples, pred, None)
        self.assertEqual(list(rep["strata"]["source"]), ["greedy", "beam_final", "beam_other"])
        self.assertEqual(rep["strata"]["source"]["beam_other"]["n_samples"], 2)
        self.assertIn("按样本来源", to_markdown(rep))


def fake_cli(behaviour):
    """假的 laplace.search.cli run 子进程：按 behaviour[seed]（ok / crash / kill）在 --out 下造一局目录。"""
    def run(cmd, cwd=None, stdout=None):
        a = dict(zip(cmd[4::2], cmd[5::2]))
        out, (ch, seed) = a["--out"], a["--runs"].split(":")
        b = behaviour.get(seed, "ok")
        behaviour[seed] = "ok"
        sd = os.path.join(out, a["--mode"], ch, seed)
        if os.path.isdir(sd):
            shutil.rmtree(sd)
        shutil.copytree(SEED_DIR, sd)
        s = json.load(open(os.path.join(sd, "summary.json")))
        s.update(seed=seed, character=ch, game_mode=a["--mode"], beam_width=int(a["--beam"]))
        if b == "ok":
            json.dump(s, open(os.path.join(sd, "summary.json"), "w"))
        else:
            os.remove(os.path.join(sd, "summary.json"))
        if b == "kill":
            return -9
        row = s if b == "ok" else {"character": ch, "seed": seed, "crash": "RuntimeError: boom"}
        with open(os.path.join(out, "runs.jsonl"), "a") as f:
            f.write(json.dumps(row) + "\n")
        return 0
    return run


def fake_catalog(out):
    with open(os.path.join(out, "catalog.json"), "w") as f:
        json.dump({"formatVersion": 2, "gameVersion": "0.114.0"}, f)
    return {}


BEAM_PLAN = {"name": "t-beam", "seed_prefix": "TB", "shard_size": 10,
             "items": [{"task": "beam", "characters": ["IRONCLAD", "SILENT"], "policies": ["beam4"], "mode": "Standard",
                        "ascension": 10, "runs": 2, "extra": {"max_combats": 60}}]}


class BeamCollectTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.pd = os.path.join(self.tmp, "plan")
        self.out = os.path.join(self.tmp, "results")
        self.plan, self.jobs, self.shards = P.build(BEAM_PLAN)
        P.write_plan_dir(self.plan, self.jobs, self.shards, self.pd)
        self.patches = [mock.patch.object(C, "build_fingerprint", return_value={"fingerprint": "f" * 16, "files": {}, "missing": []}),
                        mock.patch.object(C, "code_version", return_value={"commit": "abc", "dirty": False, "source": "git"}),
                        mock.patch.object(guard, "game_running", return_value=False),
                        mock.patch.object(guard, "snapshot", return_value={"save": {}, "mods": {}, "cs": {}, "save_missing_note": None}),
                        mock.patch("laplace.search.cli.load_catalog", side_effect=fake_catalog)]
        for p in self.patches:
            p.start()
        self.calls = []

    def tearDown(self):
        for p in self.patches:
            p.stop()
        shutil.rmtree(self.tmp)

    def run_shard(self, behaviour, **kw):
        fake = fake_cli(behaviour)

        def rec(cmd, **k):
            self.calls.append(cmd)
            return fake(cmd, **k)
        with mock.patch.object(B, "_spawn", side_effect=rec):
            return S.process_shard(self.plan, self.shards[0], self.out, 2, log=lambda s: None, beam_workers=2, **kw)

    def test_plan_validation(self):
        with self.assertRaises(ValueError):
            P.build({**BEAM_PLAN, "items": [{**BEAM_PLAN["items"][0], "policies": ["Balanced"]}]})
        with self.assertRaises(ValueError):
            P.build({**BEAM_PLAN, "items": [{**BEAM_PLAN["items"][0], "policies": ["beam"]}]})
        self.assertEqual(B.beam_width("beam6"), 6)
        self.assertEqual({j["policy"] for j in self.jobs}, {"beam4"})

    def test_run_resume_retry_and_verify(self):
        seeds = sorted(j["seed"] for j in self.shards[0]["jobs"])
        m = self.run_shard({seeds[0]: "crash", seeds[1]: "kill"}, max_attempts=1)
        self.assertEqual(m["counts"], {"ok": 2, "failed": 2})        # kill：退出码非 0、没有摘要 → failed
        cmd = self.calls[0]
        self.assertEqual(cmd[1:4], ["-m", "laplace.search.cli", "run"])
        a = dict(zip(cmd[4::2], cmd[5::2]))
        self.assertEqual((a["--beam"], a["--workers"], a["--max-combats"]), ("4", "2", "60"))
        sdir = S.shard_dir(self.out, self.plan["name"], self.shards[0]["shard"])
        self.assertEqual(sorted(os.listdir(os.path.join(sdir, "poisoned", "attempt-01", "beam"))), seeds[:2])
        ok = [r for r in m["runs"] if r["status"] == "ok"]
        self.assertTrue(all(r["beam_dir"].startswith("attempt-01/beam/") and len(r["logs"]) == 3 for r in ok))
        self.assertTrue(all(r["combats"] == 4 for r in ok))
        _, errors, warnings, _ = V.verify([self.out])
        self.assertEqual(errors, [])
        self.assertEqual(sum("failed" in w for w in warnings), 2)
        # 续跑：已完成的种子跳过，失败局不重跑
        n = len(self.calls)
        m = self.run_shard({})
        self.assertEqual(len(self.calls), n)
        # 重试失败局
        m = self.run_shard({}, retry_failed=True)
        self.assertEqual(len(self.calls), n + 2)
        self.assertTrue(m["complete"])
        summary, errors, _, index = V.verify([self.out], [self.pd])
        self.assertEqual(errors, [])
        self.assertEqual(summary["status"], {"ok": 4})
        self.assertEqual(summary["combats"], 16)
        # 拷一份进另一个目录 → 一局重复
        shutil.copytree(os.path.join(self.out, self.plan["name"]), os.path.join(self.out, "copy"))
        _, errors, _, _ = V.verify([self.out])
        self.assertTrue(any("重复" in e for e in errors))
        shutil.rmtree(os.path.join(self.out, "copy"))
        # 战斗日志被截断 → 条数不符
        r0 = [r for r in m["runs"] if r["status"] == "ok"][0]
        cp = os.path.join(sdir, r0["beam_dir"], "combats.jsonl")
        _write_rows(cp, _rows(cp)[:3])
        _, errors, _, _ = V.verify([self.out])
        self.assertTrue(any("combats.jsonl 3 条" in e for e in errors))

    def test_guard_trip_stops(self):
        def tripped(cmd, **k):
            fake_cli({})(cmd, **k)
            return B.GUARD_RC
        with mock.patch.object(B, "_spawn", side_effect=tripped):
            with self.assertRaises(S.GuardTripped):
                S.process_shard(self.plan, self.shards[0], self.out, 2, log=lambda s: None)


class BeamDirectVerifyTest(unittest.TestCase):
    """今晚云端的用法：绕过驱动器直接调 laplace.search.cli run，每路一个 --out、里面多局。"""

    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.out = os.path.join(self.tmp, "beam4-0")
        shutil.copytree(BEAM_OUT, self.out)

    def tearDown(self):
        shutil.rmtree(self.tmp)

    def test_direct_dir(self):
        summary, errors, warnings, index = V.verify([self.tmp])
        self.assertEqual(errors, [])
        self.assertEqual(summary["beam_direct_complete"], 1)
        self.assertEqual(index[0]["policy"], "beam4")
        e, _, info = B.check_seed_dir(os.path.join(self.out, "Standard", "IRONCLAD", "BEAM-IRONCLAD-01"))
        self.assertEqual(e, [])
        self.assertTrue(info["audit"]["clean"])

    def test_incomplete_crash_and_audit(self):
        # 半截局（正在跑或被杀）：错误；runs.jsonl 记了 crash：只提醒
        half = os.path.join(self.out, "Standard", "SILENT", "S2")
        os.makedirs(half)
        open(os.path.join(half, "layers.jsonl"), "w").close()
        _, errors, _, _ = V.verify([self.tmp])
        self.assertTrue(any("没有 summary.json" in e for e in errors))
        with open(os.path.join(self.out, "runs.jsonl"), "w") as f:
            f.write(json.dumps({"character": "SILENT", "seed": "S2", "crash": "RuntimeError: x"}) + "\n")
        summary, errors, warnings, _ = V.verify([self.tmp])
        self.assertEqual(errors, [])
        self.assertTrue(any("崩溃" in w for w in warnings))
        # audit：战斗房没有开战
        lp = os.path.join(self.out, "Standard", "IRONCLAD", "BEAM-IRONCLAD-01", "layers.jsonl")
        L = _rows(lp)
        x = next(b for r in L for g in ("survivors", "pruned") for b in r[g] if "combat:solve" in (b.get("room_actions") or []))
        x["room_actions"] = [k for k in x["room_actions"] if k != "combat:solve"]
        _write_rows(lp, L)
        _, errors, _, _ = V.verify([self.tmp])
        self.assertTrue(any("进了战斗房却没开战" in e for e in errors))


if __name__ == "__main__":
    unittest.main()
