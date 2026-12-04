"""laplace.rl.rollout 的动态领任务（不需要宿主）：假执行体代替外壳。每个任务恰好执行一次、返回顺序与 static 相同、
慢进程的剩余任务被别的进程接走、子进程整个死掉时它手上那一局记 crash 而其余照常、static 路径的分片不变。"""
import os
import time
import unittest

from laplace.rl import rollout as ro


class FakeExec:
    """job = (种子, tau, 是否记录, 采样编号, 用时秒[, "die" = 领到就整个进程退出])。返回带执行进程信息的摘要；执行记录追加到 common["log"] 目录。"""

    def __init__(self, idx, c):
        self.idx, self.c = idx, c

    def run(self, job):
        if len(job) > 5 and job[5] == "die":
            os._exit(3)
        time.sleep(job[4])
        with open(os.path.join(self.c["log"], f"{job[0]}.{os.getpid()}"), "a") as f:
            f.write("x")
        return {"seed": job[0], "tau": job[1], "idx": self.idx, "t": time.time()}

    def close(self):
        pass


class TestDispatch(unittest.TestCase):
    def setUp(self):
        import tempfile
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.common = {"log": self.tmp.name}

    def runs(self):
        out = {}
        for f in os.listdir(self.tmp.name):
            seed = f.rsplit(".", 1)[0]
            with open(os.path.join(self.tmp.name, f)) as fh:
                out[seed] = out.get(seed, 0) + len(fh.read())
        return out

    def test_static_order_matches_static_chunks(self):
        for n, procs in ((10, 3), (7, 7), (3, 8), (60, 7)):
            jobs = list(range(n))
            want = [x for i in range(procs) for x in jobs[i::procs]]
            self.assertEqual([jobs[j] for j in ro.static_order(n, procs)], want)
            self.assertEqual([jobs[j] for j in ro.static_order(n, min(procs, n))], want)   # 进程数多于任务时夹到 n 也一样

    def test_queue_order_eval_first(self):
        jobs = [("t1", 1.0, True, 0), ("t2", 1.0, True, 0), ("e1", 0.0, False, 0), ("t3", 1.0, True, 1), ("e2", 0.0, False, 0)]
        self.assertEqual([jobs[j][0] for j in ro.queue_order(jobs)], ["e1", "e2", "t1", "t2", "t3"])

    def test_each_once_and_order(self):
        jobs = [(f"s{j:02d}", 1.0 if j % 4 else 0.0, True, 0, 0.01) for j in range(23)]
        res = ro.dispatch_dynamic(jobs, 4, self.common, FakeExec, poll_s=0.5)
        self.assertEqual([r["seed"] for r in res], [jobs[j][0] for j in ro.static_order(23, 4)])
        self.assertEqual(self.runs(), {j[0]: 1 for j in jobs})

    def test_slow_worker_rest_taken_by_others(self):
        # 第一个入队的任务（评测局）要 3 秒，其余 0.05 秒：领到它的进程只打这一局，其余全被别的进程接走
        jobs = [(f"s{j:02d}", 1.0, True, 0, 0.05) for j in range(30)] + [("slow", 0.0, False, 0, 3.0)]
        t0 = time.time()
        res = ro.dispatch_dynamic(jobs, 3, self.common, FakeExec, poll_s=0.5)
        wall = time.time() - t0
        by = {r["seed"]: r["idx"] for r in res}
        slow_idx = by["slow"]
        self.assertEqual([s for s, i in by.items() if i == slow_idx], ["slow"])
        self.assertEqual(self.runs(), {j[0]: 1 for j in jobs})
        self.assertLess(wall, 3.0 + 1.5 + 4.0)      # 不会是静态分片的 3 秒 + 10×0.05 叠加以上太多；主要看上面的归属断言

    def test_worker_death_marks_crash_and_continues(self):
        jobs = [(f"s{j:02d}", 1.0, True, 0, 0.05, "die" if j == 5 else None) for j in range(12)]
        res = ro.dispatch_dynamic(jobs, 3, self.common, FakeExec, poll_s=0.3)
        self.assertEqual(len(res), 12)
        crashed = [r for r in res if r.get("crash")]
        self.assertEqual([r["seed"] for r in crashed], ["s05"])          # 领到 s05 的进程直接退出
        self.assertIn("worker_died", crashed[0]["crash"])
        self.assertEqual([r["seed"] for r in res], [jobs[j][0] for j in ro.static_order(12, 3)])
        self.assertEqual(self.runs(), {j[0]: 1 for j in jobs if j[0] != "s05"})

    def test_all_workers_dead(self):
        jobs = [("a", 1.0, True, 0, 0.0, "die"), ("b", 1.0, True, 0, 0.0, "die")]
        res = ro.dispatch_dynamic(jobs, 1, self.common, FakeExec, poll_s=0.3)
        self.assertEqual([r["seed"] for r in res], ["a", "b"])
        self.assertTrue(all("worker_died" in r["crash"] for r in res))

    def test_empty(self):
        self.assertEqual(ro.dispatch_dynamic([], 3, self.common, FakeExec), [])

    def test_bad_dispatch(self):
        with self.assertRaises(ValueError):
            ro.run_round([], "p", self.tmp.name, 1, None, dispatch="fast")



class TestGuardOpts(unittest.TestCase):
    """健壮性选项经 ShellExec 传到外壳：combat_budget_ms 进 solve_combat、over_budget 计进本局摘要；call_timeout_s 挂到外壳上。
    用假外壳（tests/data/fake_shell.py 的 BUDGET 种子），策略换成假的（不读检查点）。"""

    def setUp(self):
        import sys
        import tempfile
        from unittest import mock

        from laplace.host_client import client
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        fake = os.path.join(os.path.dirname(__file__), "data", "fake_shell.py")
        self.shells = []

        def new_shell(out, idx):
            sh = client.Shell(os.path.join(out, f"shell-{idx}.stderr.log"), cmd=[sys.executable, fake])
            self.shells.append(sh)
            return sh

        class Pol:
            stats = {}

            def __init__(self, *a, **k):
                pass

            def observe_combat(self, log):
                pass

        for p in (mock.patch.object(client.guard, "game_running", return_value=False),
                  mock.patch.object(ro, "_new_shell", side_effect=new_shell),
                  mock.patch.object(ro, "load_catalog", return_value={}),
                  mock.patch.object(ro, "_scorer", return_value=None),
                  mock.patch.object(ro, "NeuralPolicy", Pol)):
            p.start()
        self.addCleanup(mock.patch.stopall)

    def common(self, opts):
        return {"prefix": "x", "scratch": self.tmp.name, "cat_path": None, "mode": "Dread", "recycle": 25,
                "train_presets": None, "guard_opts": opts}

    def test_budget_forwarded_and_counted(self):
        ex = ro.ShellExec(0, self.common({"combat_budget_ms": 300000, "call_timeout_s": 60.0}))
        self.addCleanup(ex.close)
        g = ex.run(("BUDGET", 0.0, False, 0))
        self.assertEqual(g["combats"], 1)
        self.assertEqual(g["over_budget_combats"], 1)
        self.assertIn("X:over_budget", g["labels"])
        self.assertEqual(self.shells[0].call_timeout_s, 60.0)

    def test_no_opts_old_behavior(self):
        ex = ro.ShellExec(0, self.common(None))
        self.addCleanup(ex.close)
        g = ex.run(("BUDGET", 0.0, False, 0))
        self.assertEqual(g["over_budget_combats"], 0)
        self.assertIsNone(self.shells[0].call_timeout_s)


class TestPeekAndGuardOpts(unittest.TestCase):
    """peek（策略输入 v4 的外壳预看开关）与健壮性选项 guard_opts 经 run_round 传到 play_game / 外壳：
    static（worker 的第 9 项选项字典）与 dynamic（common 字典）两条路径 × peek 开 / 关 × guard_opts 有 / 无。
    play_game 换成记录参数的假函数，外壳换成假对象，存档保护换成空的上下文。"""

    class _Sh:
        call_timeout_s = "unset"

        def alive(self):
            return True

    def setUp(self):
        import contextlib
        import tempfile
        from unittest import mock

        from laplace.host_client import guard
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.calls, self.shells = [], []

        def play_game(sh, seed, prefix, tau, catalog, **kw):
            self.calls.append(kw)
            return {"seed": seed, "tau": tau}, []

        def new_shell(out, idx):
            sh = self._Sh()
            self.shells.append(sh)
            return sh

        class G:
            ok, report = True, []

        @contextlib.contextmanager
        def fake_guard(*a, **k):
            yield G()

        self.captured = {}

        def fake_dispatch(jobs, procs, common, exec_cls):
            self.captured["common"] = common
            ex = exec_cls(0, common)
            try:
                return [ex.run(j) for j in jobs]
            finally:
                ex.close()

        for p in (mock.patch.object(ro, "play_game", side_effect=play_game),
                  mock.patch.object(ro, "_new_shell", side_effect=new_shell),
                  mock.patch.object(ro, "load_catalog", return_value={}),
                  mock.patch.object(ro, "_close_quietly", return_value=None),
                  mock.patch.object(guard, "Guard", fake_guard),
                  mock.patch.object(ro, "dispatch_dynamic", side_effect=fake_dispatch)):
            p.start()
        self.addCleanup(mock.patch.stopall)

    def test_four_combos_both_paths(self):
        opts_full = {"combat_budget_ms": 300000, "call_timeout_s": 60.0}
        for dispatch in ("static", "dynamic"):
            for peek in (False, True):
                for go in (None, opts_full):
                    with self.subTest(dispatch=dispatch, peek=peek, guard_opts=go):
                        self.calls.clear()
                        self.shells.clear()
                        allr, gd = ro.run_round([("S1", 1.0, True, 0), ("S2", 0.0, False, 0)], "p", self.tmp.name, 1, None,
                                                dispatch=dispatch, peek=peek, guard_opts=go)
                        self.assertTrue(gd["guard_ok"])
                        self.assertEqual([g["seed"] for g in allr], ["S1", "S2"])
                        self.assertEqual(len(self.calls), 2)
                        for kw in self.calls:
                            self.assertIs(kw["peek"], peek)
                            self.assertEqual(kw["combat_budget_ms"], go["combat_budget_ms"] if go else None)
                        self.assertTrue(self.shells)
                        self.assertEqual(self.shells[0].call_timeout_s, go["call_timeout_s"] if go else None)
                        if dispatch == "dynamic":
                            self.assertIs(self.captured["common"]["peek"], peek)
                            self.assertEqual(self.captured["common"]["guard_opts"], go)

    def test_worker_opts_compat(self):
        self.assertEqual(ro._worker_opts(None), (False, None, None))
        self.assertEqual(ro._worker_opts(True), (True, None, None))                 # 旧调用：第 9 项直接是 peek
        self.assertEqual(ro._worker_opts({"combat_budget_ms": 5, "call_timeout_s": 2.0}), (False, 5, 2.0))   # 只有健壮性选项
        self.assertEqual(ro._worker_opts({"peek": True, "combat_budget_ms": 5}), (True, 5, None))

if __name__ == "__main__":
    unittest.main()
