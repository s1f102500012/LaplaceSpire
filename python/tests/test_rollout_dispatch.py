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


if __name__ == "__main__":
    unittest.main()
