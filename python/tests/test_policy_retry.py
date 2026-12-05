"""laplace.rl.policy_retry 不需要宿主的部分：偏离路线的枚举与排序、预算截断、分层先后、LHO 拒绝、ForcingScorer 的强制与前缀核对、v4 预看。"""
import unittest

from laplace.data.holdout import HoldoutError
from laplace.rl import policy_retry as pr


def step(i, probs, floor=None, screen="card_reward"):
    return {"i": i, "floor": floor if floor is not None else i + 1, "act": 1, "screen": screen,
            "keys": [f"k{i}_{j}" for j in range(len(probs))], "probs": probs, "chosen": pr.ranked_order(probs)[0], "rank": 0}


# 假第 0 趟：步 0 很犹豫（次选 0.45），步 1 很笃定（次选 0.05），步 2 三选（次选 0.3、第 3 选 0.2），步 3 只剩 1 个候选不会出现（策略步至少 2 个）
TRAJ = [step(0, [0.55, 0.45]), step(1, [0.05, 0.95]), step(2, [0.5, 0.3, 0.2]), step(3, [0.65, 0.35])]


class TestEnumerate(unittest.TestCase):
    def test_ranked_order_ties_lowest_index(self):
        self.assertEqual(pr.ranked_order([0.3, 0.4, 0.3]), [1, 0, 2])

    def test_dev_info(self):
        d = pr.dev_info(TRAJ[1], 1)
        self.assertEqual((d["key_from"], d["key_to"], d["p_from"], d["p_to"]), ("k1_1", "k1_0", 0.95, 0.05))
        self.assertIsNone(pr.dev_info(TRAJ[0], 2))

    def test_depth1_prob_order(self):
        c = pr.child_candidates([], TRAJ, 2, "prob")
        self.assertEqual([(d[-1]["step"], d[-1]["rank"]) for _, d in c], [(0, 1), (3, 1), (2, 1), (1, 1)])

    def test_depth1_gap_order(self):
        c = pr.child_candidates([], TRAJ, 2, "gap")
        # 概率差：步 0 0.10、步 2 0.20、步 3 0.30、步 1 0.90
        self.assertEqual([d[-1]["step"] for _, d in c], [0, 2, 3, 1])

    def test_top3(self):
        c = pr.child_candidates([], TRAJ, 3, "prob")
        pairs = [(d[-1]["step"], d[-1]["rank"]) for _, d in c]
        self.assertIn((2, 2), pairs)
        self.assertEqual(len(pairs), 5)          # 4 个次选 + 步 2 的第 3 选

    def test_depth2_after_last_dev(self):
        parent = [pr.dev_info(TRAJ[2], 1)]
        c = pr.child_candidates(parent, TRAJ, 2, "prob")
        self.assertEqual([[x["step"] for x in d] for _, d in c], [[2, 3]])
        self.assertAlmostEqual(c[0][0], -0.3 * 0.35)

    def test_plan_of(self):
        self.assertEqual(pr.plan_of([pr.dev_info(TRAJ[0], 1), pr.dev_info(TRAJ[2], 1)]), {0: 1, 2: 1})


class TestScheduler(unittest.TestCase):
    def drive(self, sched, outcome):
        """outcome(route) → (steps, won)。顺序打完，返回打过的 (深度, 偏离) 列表。"""
        played = []
        while True:
            r = sched.next()
            if r is None:
                return played
            played.append((r["depth"], tuple((d["step"], d["rank"]) for d in r["devs"])))
            steps, won = outcome(r)
            sched.report(r["id"], steps, won)

    def test_budget_truncation(self):
        s = pr.Scheduler(max_routes=3, max_dev=1)
        played = self.drive(s, lambda r: (TRAJ, False))
        self.assertEqual(played, [(0, ()), (1, ((0, 1),)), (1, ((3, 1),))])
        self.assertEqual(s.leftover(), {1: 2})

    def test_stop_on_win(self):
        s = pr.Scheduler(max_routes=10, max_dev=2)
        played = self.drive(s, lambda r: (TRAJ, r["id"] == 2))
        self.assertEqual(len(played), 3)

    def test_route0_win_no_retry(self):
        s = pr.Scheduler(max_routes=10, max_dev=2)
        self.assertEqual(len(self.drive(s, lambda r: (TRAJ, True))), 1)

    def test_layers_strictly_ordered(self):
        s = pr.Scheduler(max_routes=100, max_dev=2)
        played = self.drive(s, lambda r: (TRAJ, False))
        depths = [d for d, _ in played]
        self.assertEqual(depths, sorted(depths))
        self.assertEqual(depths.count(1), 4)
        # 第 2 层：每条第 1 层路线只在自己的偏离点之后再偏离
        for d, devs in played:
            if d == 2:
                self.assertLess(devs[0][0], devs[1][0])
        # 第 2 层按乘积排序：(0,1)+(3,1) = 0.45*0.35 最大，排第一
        self.assertEqual([x for x in played if x[0] == 2][0][1], ((0, 1), (3, 1)))

    def test_max_dev_zero(self):
        s = pr.Scheduler(max_routes=10, max_dev=0)
        self.assertEqual(len(self.drive(s, lambda r: (TRAJ, False))), 1)

    def test_max_per_depth(self):
        s = pr.Scheduler(max_routes=100, max_dev=2, max_per_depth=2)
        played = self.drive(s, lambda r: (TRAJ, False))
        self.assertEqual([d for d, _ in played], [0, 1, 1, 2, 2])

    def test_waits_for_report(self):
        s = pr.Scheduler(max_routes=10, max_dev=1)
        r0 = s.next()
        self.assertIsNone(s.next())             # 第 0 趟没 report 前，第 1 层候选不存在
        s.report(r0["id"], TRAJ, False)
        self.assertEqual(s.next()["depth"], 1)

    def test_error_route_not_expanded(self):
        s = pr.Scheduler(max_routes=10, max_dev=1)
        r0 = s.next()
        s.report(r0["id"], [], False)
        self.assertIsNone(s.next())

    def test_bad_args(self):
        with self.assertRaises(ValueError):
            pr.Scheduler(5, 1, top_k=1)
        with self.assertRaises(ValueError):
            pr.Scheduler(5, 1, mode="time")


class TestSeeds(unittest.TestCase):
    def test_expand(self):
        self.assertEqual(pr.expand_seeds(prefix="DRX-DEFECT-", rng="1-3"), ["DRX-DEFECT-001", "DRX-DEFECT-002", "DRX-DEFECT-003"])
        self.assertEqual(pr.expand_seeds(seeds="A, B,A"), ["A", "B"])
        with self.assertRaises(ValueError):
            pr.expand_seeds()

    def test_reject_lho(self):
        with self.assertRaises(HoldoutError):
            pr.reject_holdout(["DRX-DEFECT-001", "LHO-DEFECT-007"])
        with self.assertRaises(HoldoutError):
            pr.reject_holdout(pr.expand_seeds(prefix="lho-defect-", rng="1"))
        self.assertEqual(pr.reject_holdout(["DRX-DEFECT-001"]), ["DRX-DEFECT-001"])

    def test_main_rejects_lho_before_host(self):
        with self.assertRaises(HoldoutError):
            pr.main(["--ckpt", "/nonexistent", "--seeds", "LHO-DEFECT-001", "--out", "/nonexistent/out"])

    def test_main_procs_cap(self):
        with self.assertRaises(SystemExit):
            pr.main(["--ckpt", "/nonexistent", "--seeds", "DRX-DEFECT-001", "--out", "/nonexistent/out", "--procs", "999"])


class TestForcingScorer(unittest.TestCase):
    def test_force_and_record(self):
        seq = [[0.7, 0.3], [0.2, 0.5, 0.3]]
        inner = lambda obs, screen, keys, fields: seq.pop(0)
        f = pr.ForcingScorer(inner)
        f.plan = {1: 2}
        obs = {"run": {"floor": 3, "act": 1}}
        self.assertEqual(f(obs, "map", ["a", "b"], [{}, {}]), [0.7, 0.3])
        self.assertEqual(f(obs, "shop", ["x", "y", "z"], [{}] * 3), [1.0, 0.0, 0.0])   # 第 3 选 = 下标 0（0.2）
        self.assertEqual([(s["chosen"], s["rank"]) for s in f.steps], [(0, 0), (0, 2)])

    def test_prefix_mismatch(self):
        inner = lambda obs, screen, keys, fields: [0.6, 0.4]
        f = pr.ForcingScorer(inner)
        f.expect = [step(0, [0.6, 0.4])]
        f.check_below = 1
        f({"run": {}}, "map", ["k0_0", "k0_1"], [{}, {}])
        self.assertIsNone(f.mismatch)
        f2 = pr.ForcingScorer(inner)
        f2.expect = [step(0, [0.6, 0.4])]
        f2.check_below = 1
        f2({"run": {}}, "map", ["other", "k0_1"], [{}, {}])
        self.assertEqual(f2.mismatch["step"], 0)

    def test_summarize(self):
        res = [{"seed": "a", "won_depth": 0, "won_route": 0, "routes": [{"wall_s": 1}], "wall_s": 1},
               {"seed": "b", "won_depth": 1, "won_route": 2, "routes": [{"wall_s": 1}] * 3, "wall_s": 3},
               {"seed": "c", "won_depth": None, "routes": [{"wall_s": 1}] * 6, "wall_s": 6},
               {"seed": "d", "error": "x", "routes": [], "wall_s": 0}]
        s = pr.summarize(res, 2)
        self.assertEqual((s["won_dev_le_0"], s["won_dev_le_1"], s["won_dev_le_2"], s["seed_errors"]), (1, 2, 2, 1))
        self.assertEqual(s["avg_routes"], round(10 / 3, 2))
        self.assertEqual(s["won_within_routes"], {"1": 1, "2": 1, "5": 2, "10": 2, "20": 2, "40": 2})


class FakeShell:
    """按 ShellProgram.cs 的槽位语义：reset 清空全部槽位；restore 按槽位找不到报 no_such_slot；restore data 以同名槽位登记。"""

    def __init__(self, fail_restore=False):
        self.slots, self.calls, self.fail_restore, self.state = {}, [], fail_restore, 0

    def resp(self):
        return {"screen": "map", "observation": {"run": {"floor": self.state}}, "legal_actions": [{"key": "x"}]}

    def call(self, cmd, **kw):
        from laplace.host_client.client import ShellError
        self.calls.append((cmd, "data" in kw))
        if cmd == "reset":
            self.slots.clear()
            self.state = 0
            return self.resp()
        if cmd == "snapshot":
            self.slots[kw["slot"]] = self.state
            return {"slot": kw["slot"], **({"data": {"floor": self.state}} if kw.get("export") else {})}
        if cmd == "restore":
            if self.fail_restore:
                raise ShellError("restore_failed", "坏快照")
            if "data" in kw:
                self.slots[kw["slot"]] = kw["data"]["floor"]
            elif kw["slot"] not in self.slots:
                raise ShellError("no_such_slot", f"没有快照槽位 {kw['slot']}")
            self.state = self.slots[kw["slot"]]
            return self.resp()
        if cmd == "drop":
            self.slots.pop(kw["slot"], None)
            return {}
        raise AssertionError(cmd)


class DummyState:
    def __init__(self):
        self.scorer = pr.ForcingScorer(lambda *a: None)
        self.pol = None

    def clone(self, shared):
        return DummyState()


class Args:
    fork, max_dev, mode, asc = "snapshot", 2, "Dread", 10


class TestSnapshotRestore(unittest.TestCase):
    def runner(self, sh, tmp):
        r = pr.SeedRunner(sh, "DRX-DEFECT-141", "p", None, None, Args(), snap_dir=tmp)
        r.fresh_state = DummyState
        import laplace.rl.policy_retry as m
        self._orig = m._shared_objs
        m._shared_objs = lambda pol, inner: []
        self.addCleanup(setattr, m, "_shared_objs", self._orig)
        return r

    def route(self, rid, parent, step, depth=1):
        return {"id": rid, "depth": depth, "parent": parent, "score": 0,
                "devs": [{"step": step, "rank": 1, "p_to": 0.4, "p_from": 0.6}] if step is not None else []}

    def test_reset_then_fork_restores_from_disk(self):
        """第 0 趟取了快照 → 一条从头开打的路线（reset 清空外壳槽位）→ 再从第 0 趟的快照分叉：要从盘上恢复。"""
        import tempfile
        with tempfile.TemporaryDirectory() as tmp:
            sh = FakeShell()
            r = self.runner(sh, tmp)
            r.snaps[0] = {}
            sh.state = 12
            r.take_snapshot("r0n20")
            r.snaps[0][20] = ("r0n20", DummyState())
            _, _, st1 = r.start(self.route(1, 0, 1), [])            # 偏离步 1：没有 ≤ 1 的快照，从头 reset
            self.assertEqual(st1["kind"], "reset")
            self.assertEqual(sh.slots, {})
            resp, _, st2 = r.start(self.route(2, 0, 22), [])
            self.assertEqual((st2["kind"], st2["via"], st2["n_done"]), ("fork", "data", 20))
            self.assertEqual(resp["observation"]["run"]["floor"], 12)
            self.assertIn("r0n20", sh.slots)                           # 重新登记后下一次直接按槽位
            _, _, st3 = r.start(self.route(3, 0, 25), [])
            self.assertEqual(st3["via"], "slot")
            self.assertEqual(r.reimports, 1)

    def test_child_inherits_parent_snapshots(self):
        import tempfile
        with tempfile.TemporaryDirectory() as tmp:
            sh = FakeShell()
            r = self.runner(sh, tmp)
            r.snaps[0] = {}
            for n in (5, 20):
                r.take_snapshot(f"r0n{n}")
                r.snaps[0][n] = (f"r0n{n}", DummyState())
            r.start(self.route(1, 0, 7), [])
            self.assertEqual(sorted(r.snaps[1]), [5])                  # 只继承 n ≤ 偏离点的
            r.start(self.route(2, 0, 1), [])                           # 从头 reset 的路线也继承（这里为空）
            self.assertEqual(r.snaps[2], {})

    def test_restore_failure_falls_back_to_replay(self):
        import tempfile
        with tempfile.TemporaryDirectory() as tmp:
            sh = FakeShell(fail_restore=True)
            r = self.runner(sh, tmp)
            r.snaps[0] = {}
            r.take_snapshot("r0n20")
            r.snaps[0][20] = ("r0n20", DummyState())
            _, st, start = r.start(self.route(1, 0, 22), [])
            self.assertEqual(start["kind"], "reset")
            self.assertIn("restore_failed", start["fallback"])
            self.assertEqual(st.scorer.plan, {22: 1})
            self.assertEqual(st.scorer.check_below, 22)

    def test_drop_all_removes_files(self):
        import os
        import tempfile
        with tempfile.TemporaryDirectory() as tmp:
            d = os.path.join(tmp, "snaps")
            r = self.runner(FakeShell(), d)
            r.take_snapshot("r0n1")
            self.assertTrue(os.path.exists(os.path.join(d, "r0n1.json.gz")))
            r.drop_all()
            self.assertFalse(os.path.exists(d))

    def test_summary_counts(self):
        res = [{"seed": "a", "won_depth": None, "wall_s": 1,
                "routes": [{"start": {"kind": "fork", "via": "data"}}, {"start": {"kind": "reset", "fallback": "x"}},
                           {"start": {}, "prefix_mismatch": {"step": 1}}]},
               {"seed": "b", "error": "ShellError('no_such_slot')", "routes": [{}], "wall_s": 0}]
        s = pr.summarize(res, 2)
        self.assertEqual((s["restore_from_disk"], s["restore_fallbacks"], s["prefix_mismatches"], s["seed_errors"]), (1, 1, 1, 1))
        self.assertEqual(s["seed_error_list"][0]["seed"], "b")


class PeekShell:
    """reset → 地图 → 事件 → 结束；记下 step 的动作。"""

    def __init__(self):
        self.screens, self.calls = ["map", "event", "game_over"], []

    def resp(self):
        return {"screen": self.screens[0], "observation": {"run": {"floor": 1, "act": 1}}, "legal_actions": [{"key": "a"}, {"key": "b"}]}

    def call(self, cmd, **kw):
        self.calls.append(cmd)
        if cmd == "reset":
            return self.resp()
        if cmd == "step":
            self.screens.pop(0)
            return self.resp()
        raise AssertionError(cmd)


class PeekPol:
    def __init__(self):
        self.seen = []

    def act(self, resp):
        self.seen.append((resp["screen"], resp.get("peek")))
        return "a"


class PeekInner:
    def __init__(self, wants):
        self.wants_peek = wants


class TestRetryPeek(unittest.TestCase):
    """v4 检查点（打分函数 wants_peek）：每个局外步在 pol.act 之前照 rollout 调 attach_peek，预看放进 resp["peek"]。"""

    def play(self, wants, no_peek=False):
        import laplace.search.policy_actor as pa

        got = []

        def fake_attach(sh, resp, model, stats=None):
            got.append((resp["screen"], model))
            stats["n"] = stats.get("n", 0) + 1
            resp["peek"] = {"pk": resp["screen"]}
            return resp["peek"]

        orig = pa.attach_peek
        pa.attach_peek = fake_attach
        self.addCleanup(setattr, pa, "attach_peek", orig)

        class A:
            fork, max_dev, mode, asc, max_steps = "replay", 0, "Dread", 10, 50

        A.no_peek = no_peek
        inner = PeekInner(wants)
        r = pr.SeedRunner(PeekShell(), "DRX-DEFECT-141", "p", None, inner, A())
        pol = PeekPol()

        def fresh():
            st = pr.RunState(pol, pr.ForcingScorer(inner))
            return st

        r.fresh_state = fresh
        rec = r.play({"id": 0, "depth": 0, "parent": None, "devs": [], "score": 0}, None)
        return rec, got, pol, inner

    def test_v4_takes_peek_before_act(self):
        rec, got, pol, inner = self.play(True)
        self.assertEqual([g[0] for g in got], ["map", "event"])
        self.assertTrue(all(m is inner for _, m in got))
        self.assertEqual(pol.seen, [("map", {"pk": "map"}), ("event", {"pk": "event"})])
        self.assertEqual(rec["peek_n"], 2)

    def test_old_ckpt_or_no_peek_unchanged(self):
        for wants, no_peek in ((False, False), (True, True)):
            rec, got, pol, _ = self.play(wants, no_peek)
            self.assertEqual(got, [])
            self.assertEqual(pol.seen, [("map", None), ("event", None)])
            self.assertNotIn("peek_n", rec)

    def test_forcing_scorer_declares_potion_decisions(self):
        """药水取舍的检查点：ForcingScorer 随内层声明 potion_decisions，NeuralPolicy 的 potion_on 才会开（否则走底座规则）。"""
        class Inner:
            potion_decisions = True

            def __call__(self, *a, **k):
                return None

        self.assertTrue(pr.ForcingScorer(Inner()).potion_decisions)
        self.assertFalse(pr.ForcingScorer(lambda *a: None).potion_decisions)

    def test_forcing_scorer_forwards_peek(self):
        seen = []

        class Inner:
            wants_peek = True

            def __call__(self, obs, screen, keys, fields, peek=None):
                seen.append(peek)
                return [0.6, 0.4]

        f = pr.ForcingScorer(Inner())
        f({"run": {}}, "map", ["a", "b"], [{}, {}], peek={"x": 1})
        self.assertEqual(seen, [{"x": 1}])


if __name__ == "__main__":
    unittest.main()
