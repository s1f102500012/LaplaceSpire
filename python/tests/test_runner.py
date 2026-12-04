"""整局批跑 runner 的健壮性单元测试：外壳中途退出时这一局记为 crash、换新外壳继续，不丢后面的局（用假外壳，不起真外壳）。
在 python/ 目录下：python3 -m unittest tests.test_runner"""
import json
import os
import shutil
import signal
import sys
import tempfile
import unittest
from unittest import mock

from laplace.host_client import client, runner

FAKE = os.path.join(os.path.dirname(__file__), "data", "fake_shell.py")


def fake_new_shell(out, idx):
    return client.Shell(os.path.join(out, f"shell-{idx}.stderr.log"), cmd=[sys.executable, FAKE])


class RunnerCrashTest(unittest.TestCase):
    def setUp(self):
        self.out = tempfile.mkdtemp(prefix="runner-test-")
        self.addCleanup(shutil.rmtree, self.out, True)
        p1 = mock.patch.object(client.guard, "game_running", return_value=False)
        p2 = mock.patch.object(runner, "_new_shell", side_effect=fake_new_shell)
        self.started = p2.start()
        p1.start()
        self.addCleanup(mock.patch.stopall)

    def run_worker(self, seeds):
        runs = [("IRONCLAD", s, "simple") for s in seeds]
        return runner.worker((0, runs, self.out, 10, "Standard", None, None, None))

    def test_dead_shell_does_not_drop_remaining_runs(self):
        res = self.run_worker(["A", "DIE", "B", "KILL", "DIESOLVE", "C"])
        self.assertEqual([r["seed"] for r in res], ["A", "DIE", "B", "KILL", "DIESOLVE", "C"])
        by = {r["seed"]: r for r in res}
        for s in ("A", "B", "C"):
            self.assertTrue(by[s]["won"], by[s])
            self.assertIsNone(by[s].get("crash"))
            self.assertEqual(by[s]["rss_mb"], 42)
        self.assertEqual(by["DIE"]["shell_exit_code"], 3)
        self.assertIn("[fake] boom", by["DIE"]["shell_stderr_tail"])
        self.assertNotIn("[write-guard]", "\n".join(by["DIE"]["shell_stderr_tail"]))
        self.assertEqual(by["KILL"]["shell_exit_code"], -signal.SIGKILL)
        self.assertEqual(by["DIESOLVE"]["shell_exit_code"], 5)
        for s in ("DIE", "KILL", "DIESOLVE"):
            self.assertIn("外壳进程退出了", by[s]["crash"])
            self.assertIsNone(by[s]["rss_mb"])
        # 每次外壳死掉后换一个新外壳：起了 1 + 3 个
        self.assertEqual(self.started.call_count, 4)
        with open(os.path.join(self.out, "runs-0.jsonl")) as f:
            self.assertEqual(len([json.loads(x) for x in f if x.strip()]), 6)

    def test_shell_start_failure_records_remaining_as_crash(self):
        self.started.side_effect = RuntimeError("游戏本体 Slay the Spire 2 正在运行，不启动宿主")
        res = self.run_worker(["A", "B"])
        self.assertEqual([r["seed"] for r in res], ["A", "B"])
        self.assertTrue(all("shell_start_failed" in r["crash"] for r in res))

    def test_write_after_exit_raises_shell_died(self):
        sh = fake_new_shell(self.out, 9)
        self.addCleanup(sh.close)
        with self.assertRaises(client.ShellDied) as cm:
            sh.call("reset", seed="DIE")
        self.assertEqual(cm.exception.rc, 3)
        self.assertFalse(sh.alive())
        with self.assertRaises(client.ShellDied):
            sh.call("stats", check=False)  # 进程已退出：写请求时管道断开，也报 ShellDied 而不是 BrokenPipeError
        self.assertIsInstance(cm.exception, RuntimeError)

    def test_call_timeout_kills_hung_shell(self):
        # 外壳在一次请求里空转不返回：超过 call_timeout_s 就杀掉，报 ShellDied（带超时说明），不永远阻塞
        sh = fake_new_shell(self.out, 8)
        self.addCleanup(sh.close)
        sh.call_timeout_s = 1.0
        sh.call("reset", seed="HANG")
        with self.assertRaises(client.ShellDied) as cm:
            sh.call("solve_combat")
        self.assertEqual(cm.exception.rc, -signal.SIGKILL)
        self.assertIn("超过 1s 没有返回", str(cm.exception))
        self.assertFalse(sh.alive())

    def test_call_timeout_not_hit(self):
        sh = fake_new_shell(self.out, 7)
        self.addCleanup(sh.close)
        sh.call_timeout_s = 30.0
        r = sh.call("reset", seed="A")
        self.assertEqual(r["screen"], "game_over")
        self.assertTrue(sh.alive())


if __name__ == "__main__":
    unittest.main()
