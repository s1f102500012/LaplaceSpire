"""采数据驱动器（laplace.collect）与保护层平台路径的单元测试（不起外壳）。在 python/ 目录下：python3 -m unittest discover -s tests"""
import json
import os
import shutil
import tempfile
import unittest
from unittest import mock

from laplace.collect import common as C
from laplace.collect import plan as P
from laplace.collect import shard as S
from laplace.collect import throughput as T
from laplace.collect import verify as V
from laplace.host_client import guard, platform_paths

PLAN = {"name": "t-plan", "seed_prefix": "TQ", "shard_size": 5,
        "items": [{"task": "heuristic", "characters": ["IRONCLAD", "SILENT"], "policies": ["Balanced", "ThinDeck"],
                   "mode": "Standard", "ascension": 10, "runs": 2},
                  {"task": "heuristic", "characters": ["DEFECT"], "policy": "Balanced", "mode": "Dread", "ascension": 10, "runs": 3}]}


def fake_attempt(behaviour):
    """造一个假的 run_heuristic_attempt：按 behaviour[seed]（ok / error / crash / skip）写记录与日志。"""
    def run(adir, shard, jobs, procs):
        os.makedirs(os.path.join(adir, "logs"), exist_ok=True)
        with open(os.path.join(adir, "catalog.json"), "w") as f:
            json.dump({"formatVersion": 2, "gameVersion": "0.114.0"}, f)
        for j in jobs:
            b = behaviour.get(j["seed"], "ok")
            behaviour[j["seed"]] = "ok"  # 下一次再跑就正常
            rid = f"{j['character']}-{j['seed']}-{shard['mode']}-A{shard['ascension']}-{j['policy']}"
            with open(os.path.join(adir, "logs", rid + ".combat.jsonl"), "w") as f:
                f.write('{"combat_id": 1}\n{"combat_id": 2}\n')
            with open(os.path.join(adir, "logs", rid + ".macro.jsonl"), "w") as f:
                f.write('{"kind": "start"}\n' + ('{"kind": "end"}\n' if b == "ok" else ""))
            if b == "skip":
                continue  # 进程被杀：有半截日志、没有记录
            r = {"character": j["character"], "seed": j["seed"], "policy": j["policy"], "combats": 2, "won": False,
                 "wall_s": 10.0, "rss_mb": 700, "error": None}
            if b == "error":
                r["error"] = "policy_error: boom"
            if b == "crash":
                r = {"character": j["character"], "seed": j["seed"], "policy": j["policy"], "crash": "RuntimeError()"}
            with open(os.path.join(adir, "runs-0.jsonl"), "a") as f:
                f.write(json.dumps(r) + "\n")
        return True
    return run


class PlanTest(unittest.TestCase):
    def test_unique_seeds_and_shards(self):
        plan, jobs, shards = P.build(PLAN)
        self.assertEqual(len(jobs), 2 * 2 * 2 + 3)
        seeds = [j["seed"] for j in jobs]
        self.assertEqual(len(set(seeds)), len(seeds))
        self.assertTrue(all(s.startswith("TQ") and len(s) == 8 for s in seeds))
        self.assertEqual(sorted(j["seed"] for s in shards for j in s["jobs"]), sorted(seeds))
        for s in shards:  # 每片的模式 / 进阶 / 任务一致
            self.assertEqual({(j["mode"], j["ascension"], j["task"]) for j in s["jobs"]}, {(s["mode"], s["ascension"], s["task"])})
            self.assertLessEqual(len(s["jobs"]), 5)
        self.assertEqual(P.build(PLAN)[0]["plan_hash"], plan["plan_hash"])  # 确定性

    def test_validation(self):
        for bad in ({**PLAN, "seed_prefix": "a-b"}, {**PLAN, "name": "x/y"},
                    {**PLAN, "items": [{"task": "beam", "runs": 1}]},
                    {**PLAN, "items": [{"mode": "Dread", "ascension": 5, "runs": 1}]},
                    {**PLAN, "items": [{"characters": ["WATCHER"], "runs": 1}]}):
            with self.assertRaises(ValueError):
                P.build(bad)
        P.build({**PLAN, "items": [{"task": "beam", "runs": 1}], "tasks": {"beam": {"command": "true"}}})

    def test_single_character_string_and_param_policies(self):
        plan = {"name": "eps", "seed_prefix": "TE", "shard_size": 4,
                "items": [{"task": "heuristic", "characters": "DEFECT", "policies": ["GreedyElite@0.15", "Balanced@0.20"],
                           "mode": "Standard", "ascension": 10, "runs": 5}]}
        _, jobs, shards = P.build(plan)
        self.assertEqual(len(jobs), 10)
        self.assertEqual({j["character"] for j in jobs}, {"DEFECT"})
        self.assertEqual(sorted(j["policy"] for j in jobs).count("GreedyElite@0.15"), 5)
        self.assertEqual(sum(len(s["jobs"]) for s in shards), 10)
        bad = json.loads(json.dumps(plan))
        bad["items"][0]["policies"] = ["GreedyElite@2"]
        with self.assertRaises(ValueError):
            P.build(bad)

    def test_repo_plan_defect_eps(self):
        with open(os.path.join(C.REPO, "tools", "cloud", "plans", "defect-eps-a10.json")) as f:
            plan, jobs, _ = P.build(json.load(f))
        self.assertEqual({(j["character"], j["mode"], j["ascension"]) for j in jobs}, {("DEFECT", "Standard", 10)})
        pols = [j["policy"] for j in jobs]
        self.assertEqual(pols.count("GreedyElite@0.15"), pols.count("Balanced@0.20"))
        self.assertEqual(len(pols), 18000)

    def test_plan_dir_refuses_other_plan(self):
        d = tempfile.mkdtemp()
        try:
            P.write_plan_dir(*P.build(PLAN), d)
            P.write_plan_dir(*P.build(PLAN), d)  # 同一份可以重写
            with self.assertRaises(SystemExit):
                P.write_plan_dir(*P.build({**PLAN, "seed_prefix": "TZ"}), d)
        finally:
            shutil.rmtree(d)


class ShardTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.pd = os.path.join(self.tmp, "plan")
        self.out = os.path.join(self.tmp, "results")
        self.plan, self.jobs, self.shards = P.build(PLAN)
        P.write_plan_dir(self.plan, self.jobs, self.shards, self.pd)
        self.patches = [mock.patch.object(C, "build_fingerprint", return_value={"fingerprint": "f" * 16, "files": {}, "missing": []}),
                        mock.patch.object(C, "code_version", return_value={"commit": "abc", "dirty": False, "source": "git"})]
        for p in self.patches:
            p.start()

    def tearDown(self):
        for p in self.patches:
            p.stop()
        shutil.rmtree(self.tmp)

    def run_shard(self, sh, behaviour, **kw):
        with mock.patch.object(S, "run_heuristic_attempt", side_effect=fake_attempt(behaviour)):
            return S.process_shard(self.plan, sh, self.out, 2, log=lambda s: None, **kw)

    def test_resume_retry_and_verify(self):
        sh = self.shards[0]
        seeds = [j["seed"] for j in sh["jobs"]]
        beh = {seeds[0]: "error", seeds[1]: "skip", seeds[2]: "crash"}
        m = self.run_shard(sh, beh, max_attempts=1)
        self.assertEqual(m["counts"].get("failed"), 2)
        self.assertEqual(m["counts"].get("missing"), 1)
        self.assertFalse(m["complete"])
        sdir = S.shard_dir(self.out, self.plan["name"], sh["shard"])
        # 失败局与半截局的日志都进了 poisoned/
        poisoned = os.listdir(os.path.join(sdir, "poisoned", "attempt-01"))
        self.assertEqual(len(poisoned), 6)
        # 续跑：只补没有记录的那一局，失败局不重跑
        m = self.run_shard(sh, beh, max_attempts=1)
        self.assertEqual(m["invocations"][-1]["attempts"][0]["runs"], 1)
        self.assertEqual(m["counts"].get("failed"), 2)
        # 重试失败局
        m = self.run_shard(sh, beh, retry_failed=True)
        self.assertTrue(m["complete"])
        self.assertEqual(m["counts"], {"ok": len(seeds)})
        self.assertEqual(len(m["invocations"]), 3)
        self.assertEqual(sorted(os.listdir(sdir)), ["attempt-01", "attempt-02", "attempt-03", "failed.jsonl", "manifest.json", "poisoned"])
        # 再调一次：没有要跑的
        m = self.run_shard(sh, beh)
        self.assertEqual(m["invocations"][-1]["attempts"], [])
        summary, errors, warnings, index = V.verify([self.out])
        self.assertEqual(errors, [])
        self.assertEqual(summary["runs"], len(seeds))
        # 计划里其它分片没跑 → 缺局（没有记录才算缺；failed 只提醒）
        summary, errors, _, _ = V.verify([self.out], [self.pd])
        self.assertTrue(any("缺" in e for e in errors))
        # 全部分片跑完 → 无错误
        for s in self.shards[1:]:
            self.run_shard(s, {})
        summary, errors, _, _ = V.verify([self.out], [self.pd])
        self.assertEqual(errors, [])
        self.assertEqual(summary["status"], {"ok": len(self.jobs)})
        t = T.measure([self.out])
        self.assertEqual(t["runs"], len(self.jobs))
        self.assertGreater(t["runs_per_proc_hour_single_run_basis"], 0)  # 假运行瞬间完成，进程口径的墙钟是 0

    def test_verify_catches_duplicates_and_stray_files(self):
        sh = self.shards[0]
        self.run_shard(sh, {})
        sdir = S.shard_dir(self.out, self.plan["name"], sh["shard"])
        _, errors, _, _ = V.verify([self.out])
        self.assertEqual(errors, [])
        # 同一分片被拷进另一个计划目录 → 种子重复、同名日志
        shutil.copytree(os.path.join(self.out, self.plan["name"]), os.path.join(self.out, "copy"))
        _, errors, _, _ = V.verify([self.out])
        self.assertTrue(any("重复" in e for e in errors))
        self.assertTrue(any("同名日志" in e for e in errors))
        shutil.rmtree(os.path.join(self.out, "copy"))
        # 清单没记的日志、记了却不存在的日志
        logs = os.path.join(sdir, "attempt-01", "logs")
        victim = sorted(os.listdir(logs))[0]
        os.rename(os.path.join(logs, victim), os.path.join(logs, "IRONCLAD-ZZ999-Standard-A10-x.combat.jsonl"))
        _, errors, _, _ = V.verify([self.out])
        self.assertTrue(any("清单没记" in e for e in errors))
        self.assertTrue(any("不存在" in e for e in errors))

    def test_other_plan_refused(self):
        sh = self.shards[0]
        self.run_shard(sh, {})
        other = dict(self.plan, plan_hash="0" * 16)
        with mock.patch.object(S, "run_heuristic_attempt", side_effect=fake_attempt({})):
            with self.assertRaises(SystemExit):
                S.process_shard(other, sh, self.out, 2, log=lambda s: None)

    def test_command_task(self):
        plan, jobs, shards = P.build({"name": "cmd", "seed_prefix": "CQ", "shard_size": 10,
                                      "items": [{"task": "beam", "characters": ["FOOL"], "runs": 3}],
                                      "tasks": {"beam": {"command": "{python} -c \"import json,sys; json.dump({{'won': True, 'combats': 0}}, open(sys.argv[1], 'w'))\" {out}/results/{seed}.json"}}})
        with mock.patch.object(guard, "game_running", return_value=False), \
                mock.patch.object(guard, "snapshot", return_value={"save": {}, "mods": {}, "cs": {}, "save_missing_note": None}):
            m = S.process_shard(plan, shards[0], self.out, 2, log=lambda s: None)
        self.assertEqual(m["counts"], {"ok": 3})
        self.assertTrue(all(r["won"] for r in m["runs"]))


class GuardPlatformTest(unittest.TestCase):
    def test_macos_paths_unchanged_and_env_ignored(self):
        with mock.patch.dict(os.environ, {"LAPLACE_GUARD_SAVE_DIR": "/nowhere", "LAPLACE_GUARD_GAME_DIR": "/nowhere"}):
            save, game, mods = guard._default_dirs("darwin")
        self.assertEqual(save, os.path.join(guard.HOME, "Library/Application Support/SlayTheSpire2"))
        self.assertEqual(len(mods), 3)
        self.assertTrue(all(m.startswith(game) for m in mods))

    def test_linux_paths_and_override(self):
        save, game, mods = guard._default_dirs("linux")
        self.assertTrue(save.endswith("SlayTheSpire2") and ".local/share" in save or os.environ.get("XDG_DATA_HOME"))
        with mock.patch.dict(os.environ, {"LAPLACE_GUARD_SAVE_DIR": "/x/save", "LAPLACE_GUARD_GAME_DIR": "/x/game"}):
            save, game, mods = guard._default_dirs("linux")
        self.assertEqual((save, game, mods), ("/x/save", "/x/game", ["/x/game/mods"]))

    def test_missing_save_dir_is_reported_and_creation_still_caught(self):
        d = tempfile.mkdtemp()
        try:
            save = os.path.join(d, "SlayTheSpire2")
            with mock.patch.object(guard, "SAVE", save), mock.patch.object(guard, "MODS", []), \
                    mock.patch.object(guard, "USERDIRS", []), mock.patch.object(guard, "game_running", return_value=False):
                pre = guard.snapshot()
                ok, lines = guard.compare(pre, guard.snapshot(), "t")
                self.assertTrue(ok)
                self.assertTrue(any("本机没有游戏存档目录" in x for x in lines))
                os.makedirs(save)
                with open(os.path.join(save, "profile.save"), "w") as f:
                    f.write("x")
                ok, lines = guard.compare(pre, guard.snapshot(), "t")
                self.assertFalse(ok)
                self.assertTrue(any("有差异" in x for x in lines))
        finally:
            shutil.rmtree(d)

    def test_lib_name(self):
        self.assertEqual(platform_paths.rust_lib_name("darwin"), "libsts2_combat_rs.dylib")
        self.assertEqual(platform_paths.rust_lib_name("linux"), "libsts2_combat_rs.so")


if __name__ == "__main__":
    unittest.main()
